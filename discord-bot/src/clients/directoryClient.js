import { createHttpClient } from './httpClient.js';

export class DirectoryUnavailable extends Error {
  constructor(message) {
    super(message);
    this.name = 'DirectoryUnavailable';
  }
}

export class TeamExists extends Error {
  constructor(detail) {
    super(detail);
    this.name = 'TeamExists';
    this.detail = detail;
  }
}

export class TeamNotFound extends Error {
  constructor(detail) {
    super(detail);
    this.name = 'TeamNotFound';
    this.detail = detail;
  }
}

export class MembershipInvalid extends Error {
  constructor(detail) {
    super(detail);
    this.name = 'MembershipInvalid';
    this.detail = detail;
  }
}

export class AlreadyLinked extends Error {
  constructor(detail) {
    super(detail);
    this.name = 'AlreadyLinked';
    this.detail = detail;
  }
}

export class PersonExists extends Error {
  constructor(detail) {
    super(detail);
    this.name = 'PersonExists';
    this.detail = detail;
  }
}

export class EmailAlreadyRegistered extends Error {
  constructor(detail) {
    super(detail);
    this.name = 'EmailAlreadyRegistered';
    this.detail = detail;
  }
}

export class GoogleGroupsNotConfigured extends Error {
  constructor(detail) {
    super(detail);
    this.name = 'GoogleGroupsNotConfigured';
    this.detail = detail;
  }
}

export class GoogleGroupSyncConflict extends Error {
  constructor(detail) {
    super(detail);
    this.name = 'GoogleGroupSyncConflict';
    this.detail = detail;
  }
}

export class AccessLevelChangeForbidden extends Error {
  constructor(detail) {
    super(detail);
    this.name = 'AccessLevelChangeForbidden';
    this.detail = detail;
  }
}

export class PersonUpdateInvalid extends Error {
  constructor(detail) {
    super(detail);
    this.name = 'PersonUpdateInvalid';
    this.detail = detail;
  }
}

export class ChannelTeamsInvalid extends Error {
  constructor(detail) {
    super(detail);
    this.name = 'ChannelTeamsInvalid';
    this.detail = detail;
  }
}

export function createDirectoryClient({ baseUrl, apiKey, fetchImpl = fetch }) {
  const headers = { 'X-API-Key': apiKey, 'Content-Type': 'application/json' };
  const { send } = createHttpClient({
    baseUrl,
    headers,
    fetchImpl,
    networkError: () => new DirectoryUnavailable('network error reaching directory'),
    parseError: () => new DirectoryUnavailable('malformed directory response'),
  });

  async function recruitmentResult(resp, parseJson) {
    if (resp.status === 401) return 'DIRECTORY_KEY_REFUSED';
    if (resp.status === 403) {
      const body = await parseJson(resp).catch(() => null);
      return body?.detail === 'missing scope: recruitment:write:delegated'
        ? 'MISSING_SCOPE'
        : 'FORBIDDEN';
    }
    if (resp.status === 404) {
      const body = await parseJson(resp).catch(() => null);
      return ['active team not found', 'member or department missing or ineligible'].includes(
        body?.detail,
      )
        ? 'NOT_FOUND'
        : 'ENDPOINT_MISSING';
    }
    if (resp.status === 409) return 'CONFLICT';
    if (resp.status === 400 || resp.status === 422) return 'INVALID';
    if (resp.status === 200) {
      const body = await parseJson(resp);
      if (typeof body?.changed === 'boolean') return body.changed ? 'CHANGED' : 'UNCHANGED';
    }
    throw new DirectoryUnavailable('unconfirmed recruitment role change');
  }

  async function getByPath(path) {
    return send(path, {}, async (resp, parseJson) => {
      if (resp.status === 404) return null;
      if (!resp.ok) throw new DirectoryUnavailable(`directory returned ${resp.status}`);
      return parseJson(resp);
    });
  }

  return {
    getPersonByEmail(email) {
      return getByPath(`/people/by-email/${encodeURIComponent(email)}`);
    },

    getPersonByDiscordId(snowflake) {
      return getByPath(`/people/by-identifier/discord/${encodeURIComponent(snowflake)}`);
    },

    async listManageableCmsRoles({ requesterId, query, grant, signal }) {
      const params = new URLSearchParams({ requester_id: requesterId, q: query, grant });
      return send(`/cms-access/roles?${params}`, { signal }, async (resp, parseJson) => {
        if (!resp.ok) throw new DirectoryUnavailable(`directory returned ${resp.status}`);
        const roles = await parseJson(resp);
        if (!Array.isArray(roles) || roles.some((role) => typeof role !== 'string' || !role)) {
          throw new DirectoryUnavailable('malformed directory CMS role list');
        }
        return roles;
      });
    },

    async listCmsRoleOptions({ requesterId, signal }) {
      return send(
        '/cms-access/role-options',
        { headers: { 'X-On-Behalf-Of': requesterId }, signal },
        async (resp, parseJson) => {
          if (!resp.ok) throw new DirectoryUnavailable(`directory returned ${resp.status}`);
          const roles = await parseJson(resp);
          if (!Array.isArray(roles) || roles.some((role) => typeof role !== 'string' || !role)) {
            throw new DirectoryUnavailable('malformed directory CMS role list');
          }
          return roles;
        },
      );
    },

    async assignCmsRoleOwner({ requesterId, roleId, teamSlug }) {
      return send(
        `/cms-access/roles/${encodeURIComponent(roleId)}/owner`,
        {
          method: 'PUT',
          headers: { 'X-On-Behalf-Of': requesterId },
          body: JSON.stringify({ team_slug: teamSlug }),
        },
        async (resp, parseJson) => {
          if (resp.status === 403) {
            const body = await parseJson(resp).catch(() => null);
            return body?.detail === 'missing scope: cms:configure:delegated'
              ? 'MISSING_SCOPE'
              : 'FORBIDDEN';
          }
          if (resp.status === 401) return 'DIRECTORY_KEY_REFUSED';
          if (resp.status === 404) return 'NOT_FOUND';
          if (resp.status === 409) return 'CONFLICT';
          if (resp.status === 422) return 'INVALID';
          if (resp.ok) {
            const body = await parseJson(resp);
            if (typeof body?.changed === 'boolean') return body.changed ? 'CHANGED' : 'UNCHANGED';
          }
          throw new DirectoryUnavailable(`directory returned ${resp.status} for CMS ownership`);
        },
      );
    },

    async listManageableRecruitmentRoles({ requesterId, query, grant, signal }) {
      const params = new URLSearchParams({ q: query, grant });
      return send(
        `/recruitment-access/roles?${params}`,
        {
          headers: { 'X-On-Behalf-Of': requesterId },
          signal,
        },
        async (resp, parseJson) => {
          if (!resp.ok) throw new DirectoryUnavailable('recruitment roles unavailable');
          const roles = await parseJson(resp);
          if (
            !Array.isArray(roles) ||
            roles.some(
              (role) =>
                typeof role?.department_id !== 'string' || typeof role?.team_slug !== 'string',
            )
          ) {
            throw new DirectoryUnavailable('invalid recruitment roles');
          }
          return roles;
        },
      );
    },

    async listRecruitmentRecipients({ requesterId, departmentId, query, signal }) {
      const params = new URLSearchParams({ q: query });
      return send(
        `/recruitment-access/roles/${encodeURIComponent(departmentId)}/grants?${params}`,
        { headers: { 'X-On-Behalf-Of': requesterId }, signal },
        async (resp, parseJson) => {
          if (!resp.ok) throw new DirectoryUnavailable('recruitment grants unavailable');
          const recipients = await parseJson(resp);
          if (
            !Array.isArray(recipients) ||
            recipients.length > 25 ||
            recipients.some(
              (row) => typeof row?.person_id !== 'string' || typeof row?.display_name !== 'string',
            )
          )
            throw new DirectoryUnavailable('invalid recruitment grants');
          return recipients;
        },
      );
    },

    async assignRecruitmentOwner({ requesterId, departmentId, teamSlug }) {
      return send(
        `/recruitment-access/roles/${encodeURIComponent(departmentId)}/owner`,
        {
          method: 'PUT',
          headers: { 'X-On-Behalf-Of': requesterId },
          body: JSON.stringify({ team_slug: teamSlug }),
        },
        recruitmentResult,
      );
    },

    async changeRecruitmentAccess({ requesterId, personId, departmentId, grant }) {
      return send(
        '/recruitment-access/assignments',
        {
          method: 'PATCH',
          headers: { 'X-On-Behalf-Of': requesterId },
          body: JSON.stringify({ person_id: personId, department_id: departmentId, grant }),
        },
        recruitmentResult,
      );
    },

    async getComputeAccess(personId) {
      return send(
        `/compute-access/people/${encodeURIComponent(personId)}`,
        {},
        async (resp, parseJson) => {
          if (!resp.ok) throw new DirectoryUnavailable('compute access unavailable');
          const body = await parseJson(resp);
          if (
            typeof body?.active !== 'boolean' ||
            typeof body.banned !== 'boolean' ||
            (body.banned && typeof body.reason !== 'string') ||
            (body.expires_at != null && Number.isNaN(Date.parse(body.expires_at)))
          )
            throw new DirectoryUnavailable('invalid compute access');
          return body;
        },
      );
    },

    async changeComputeBan({ requesterId, personId, banned, reason, days }) {
      return send(
        '/compute-access/bans',
        {
          method: 'PATCH',
          headers: { 'X-On-Behalf-Of': requesterId },
          body: JSON.stringify({
            person_id: personId,
            banned,
            ...(banned ? { reason, ...(days ? { days } : {}) } : {}),
          }),
        },
        async (resp, parseJson) => {
          if (resp.status === 401) return 'DIRECTORY_KEY_REFUSED';
          if (resp.status === 403 || resp.status === 404) {
            const body = await parseJson(resp).catch(() => null);
            if (resp.status === 404)
              return body?.detail === 'member not found' ? 'NOT_FOUND' : 'ENDPOINT_MISSING';
            return body?.detail === 'missing scope: compute:write:delegated'
              ? 'MISSING_SCOPE'
              : 'FORBIDDEN';
          }
          if (resp.status === 400 || resp.status === 422) return 'INVALID';
          if (resp.status === 200) {
            const body = await parseJson(resp);
            if (typeof body?.changed === 'boolean') return body.changed ? 'CHANGED' : 'UNCHANGED';
          }
          throw new DirectoryUnavailable('unconfirmed compute ban change');
        },
      );
    },

    async changeCmsAccess({ requesterId, personId, roleId, grant }) {
      return send(
        '/cms-access/assignments',
        {
          method: 'PATCH',
          body: JSON.stringify({
            requester_id: requesterId,
            person_id: personId,
            role_id: roleId,
            grant,
          }),
        },
        async (resp, parseJson) => {
          if (resp.status === 403) {
            const body = await parseJson(resp).catch(() => null);
            return body?.detail === 'missing scope: cms:write' ? 'MISSING_SCOPE' : 'FORBIDDEN';
          }
          if (resp.status === 401) return 'DIRECTORY_KEY_REFUSED';
          if (resp.status === 404) return 'NOT_FOUND';
          if (resp.status === 422) return 'INVALID';
          if (resp.status === 200) {
            const body = await parseJson(resp);
            if (typeof body?.changed === 'boolean') return body.changed ? 'CHANGED' : 'UNCHANGED';
          }
          throw new DirectoryUnavailable(`directory returned ${resp.status} for CMS access`);
        },
      );
    },

    async searchPeople({ name, email }, { signal } = {}) {
      return send(
        '/people/search',
        {
          method: 'POST',
          body: JSON.stringify({ name, email, active_only: true, limit: 5 }),
          signal,
        },
        async (resp, parseJson) => {
          if (!resp.ok) throw new DirectoryUnavailable(`directory returned ${resp.status}`);
          const body = await parseJson(resp);
          if (
            !body ||
            !Array.isArray(body.matches) ||
            body.matches.length > 5 ||
            typeof body.has_more !== 'boolean' ||
            typeof body.needs_disambiguation !== 'boolean' ||
            body.matches.some(
              (p) =>
                !p ||
                typeof p.id !== 'string' ||
                !p.id ||
                typeof p.display_name !== 'string' ||
                typeof p.primary_email !== 'string' ||
                typeof p.active !== 'boolean',
            )
          )
            throw new DirectoryUnavailable('malformed directory search response');
          return {
            matches: body.matches.map(({ id, display_name, primary_email, active }) => ({
              id,
              display_name,
              primary_email,
              active,
            })),
            has_more: body.has_more,
            needs_disambiguation: body.needs_disambiguation,
          };
        },
      );
    },

    async listIdentifiers(personId) {
      return send(
        `/people/${encodeURIComponent(personId)}/identifiers`,
        {},
        async (resp, parseJson) => {
          if (resp.status === 404) return [];
          if (!resp.ok) throw new DirectoryUnavailable(`directory returned ${resp.status}`);
          return parseJson(resp);
        },
      );
    },

    async linkDiscord(personId, { externalId, handle }) {
      return send(
        `/people/${encodeURIComponent(personId)}/identifiers`,
        {
          method: 'POST',
          body: JSON.stringify({ provider: 'discord', external_id: externalId, handle }),
        },
        async (resp, parseJson) => {
          if (resp.status === 201) return parseJson(resp);
          if (resp.status === 409) {
            const body = await parseJson(resp).catch(() => ({}));
            throw new AlreadyLinked(body.detail ?? 'already linked');
          }
          throw new DirectoryUnavailable(`directory returned ${resp.status}`);
        },
      );
    },

    async addEmailIdentifier(personId, email) {
      return send(
        `/people/${encodeURIComponent(personId)}/emails`,
        {
          method: 'POST',
          body: JSON.stringify({ email }),
        },
        async (resp, parseJson) => {
          if (resp.status === 201) return parseJson(resp);
          if (resp.status === 409) {
            const body = await parseJson(resp).catch(() => ({}));
            throw new EmailAlreadyRegistered(body.detail ?? 'email already registered');
          }
          throw new DirectoryUnavailable(`directory returned ${resp.status}`);
        },
      );
    },

    async createPerson({ displayName, primaryEmail, accessLevel }) {
      return send(
        '/people',
        {
          method: 'POST',
          body: JSON.stringify({
            display_name: displayName,
            primary_email: primaryEmail,
            access_level: accessLevel,
          }),
        },
        async (resp, parseJson) => {
          if (resp.status === 201) return parseJson(resp);
          if (resp.status === 409) {
            const body = await parseJson(resp).catch(() => ({}));
            throw new PersonExists(body.detail ?? 'person already exists');
          }
          throw new DirectoryUnavailable(`directory returned ${resp.status}`);
        },
      );
    },

    async listTeams({ activeOnly } = {}) {
      const qs = activeOnly ? '?active_only=true' : '';
      return send(`/teams${qs}`, {}, async (resp, parseJson) => {
        if (!resp.ok) throw new DirectoryUnavailable(`directory returned ${resp.status}`);
        return parseJson(resp);
      });
    },

    getTeamBySlug(slug) {
      return getByPath(`/teams/by-slug/${encodeURIComponent(slug)}`);
    },

    getTeam(teamId) {
      return getByPath(`/teams/${encodeURIComponent(teamId)}`);
    },

    async createTeam({ slug, label, description }) {
      const body = { slug, label };
      if (description !== undefined) body.description = description;
      return send(
        '/teams',
        { method: 'POST', body: JSON.stringify(body) },
        async (resp, parseJson) => {
          if (resp.status === 201) return parseJson(resp);
          if (resp.status === 409) {
            const body = await parseJson(resp).catch(() => ({}));
            throw new TeamExists(body.detail ?? 'team already exists');
          }
          throw new DirectoryUnavailable(`directory returned ${resp.status}`);
        },
      );
    },

    async updateTeam(teamId, patch) {
      return send(
        `/teams/${encodeURIComponent(teamId)}`,
        {
          method: 'PATCH',
          body: JSON.stringify(patch),
        },
        async (resp, parseJson) => {
          if (resp.status === 200) return parseJson(resp);
          if (resp.status === 404) {
            const body = await parseJson(resp).catch(() => ({}));
            throw new TeamNotFound(body.detail ?? 'team not found');
          }
          if (resp.status === 409) {
            const body = await parseJson(resp).catch(() => ({}));
            throw new TeamExists(body.detail ?? 'team already exists');
          }
          throw new DirectoryUnavailable(`directory returned ${resp.status}`);
        },
      );
    },

    getPerson(personId) {
      return getByPath(`/people/${encodeURIComponent(personId)}`);
    },

    // Sends only access_level; the directory requires people:elevate for it.
    async updatePersonAccessLevel(personId, accessLevel) {
      return send(
        `/people/${encodeURIComponent(personId)}`,
        {
          method: 'PATCH',
          body: JSON.stringify({ access_level: accessLevel }),
        },
        async (resp, parseJson) => {
          if (resp.status === 200) {
            // A 200 may have committed, so a malformed body is uncertain, never a 404.
            const body = await parseJson(resp);
            if (
              !body ||
              typeof body !== 'object' ||
              Array.isArray(body) ||
              typeof body.id !== 'string'
            )
              throw new DirectoryUnavailable('malformed directory person response');
            return body;
          }
          if (resp.status === 404) return null;
          // 401/403 mean the key was refused before any write, so nothing changed.
          if (resp.status === 401 || resp.status === 403)
            throw new AccessLevelChangeForbidden(`directory refused the key (${resp.status})`);
          if (resp.status === 400 || resp.status === 409 || resp.status === 422)
            throw new PersonUpdateInvalid('Invalid access-level update');
          throw new DirectoryUnavailable(`directory returned ${resp.status}`);
        },
      );
    },

    async createMembership({ personId, teamId, roleKindId, isTeamAdmin }) {
      const payload = { person_id: personId, team_id: teamId };
      if (roleKindId !== undefined) payload.role_kind_id = roleKindId;
      if (isTeamAdmin !== undefined) payload.is_team_admin = isTeamAdmin;
      return send(
        '/memberships',
        { method: 'POST', body: JSON.stringify(payload) },
        async (resp, parseJson) => {
          if (resp.status === 201) return parseJson(resp);
          if (resp.status === 400) {
            const body = await parseJson(resp).catch(() => ({}));
            throw new MembershipInvalid(body.detail ?? 'membership invalid');
          }
          throw new DirectoryUnavailable(`directory returned ${resp.status}`);
        },
      );
    },

    async listMemberships({ teamId, personId, activeOnly, asOf, isTeamAdmin } = {}) {
      const qs = new URLSearchParams();
      if (teamId) qs.set('team_id', teamId);
      if (personId) qs.set('person_id', personId);
      if (activeOnly) qs.set('active_only', 'true');
      if (asOf) qs.set('as_of', asOf);
      if (isTeamAdmin !== undefined) qs.set('is_team_admin', String(isTeamAdmin));
      const qstr = qs.toString();
      return send(qstr ? `/memberships?${qstr}` : '/memberships', {}, async (resp, parseJson) => {
        if (!resp.ok) throw new DirectoryUnavailable(`directory returned ${resp.status}`);
        return parseJson(resp);
      });
    },

    async updateMembership(membershipId, { roleKindId, isTeamAdmin }) {
      const body = {};
      if (roleKindId !== undefined) body.role_kind_id = roleKindId;
      if (isTeamAdmin !== undefined) body.is_team_admin = isTeamAdmin;
      return send(
        `/memberships/${encodeURIComponent(membershipId)}`,
        {
          method: 'PATCH',
          body: JSON.stringify(body),
        },
        async (resp, parseJson) => {
          if (resp.status === 200) return parseJson(resp);
          if (resp.status === 404) return null;
          if (resp.status === 400 || resp.status === 422)
            throw new MembershipInvalid('Invalid membership update');
          throw new DirectoryUnavailable(`directory returned ${resp.status}`);
        },
      );
    },

    async endMembership(membershipId, endedAt) {
      return send(
        `/memberships/${encodeURIComponent(membershipId)}/end`,
        {
          method: 'POST',
          body: JSON.stringify({ ended_at: endedAt }),
        },
        async (resp, parseJson) => {
          if (resp.status === 200) return parseJson(resp);
          if (resp.status === 404) return null;
          throw new DirectoryUnavailable(`directory returned ${resp.status}`);
        },
      );
    },

    getTeamGoogleGroup(teamId) {
      return getByPath(`/teams/${encodeURIComponent(teamId)}/google-group`);
    },

    async syncTeamGoogleGroup(teamId, { signal } = {}) {
      return send(
        `/teams/${encodeURIComponent(teamId)}/google-group/sync`,
        {
          method: 'POST',
          ...(signal ? { signal } : {}),
        },
        async (resp, parseJson) => {
          if (resp.status === 200) return parseJson(resp);
          if (resp.status === 404) {
            const body = await parseJson(resp).catch(() => ({}));
            throw new TeamNotFound(body.detail ?? 'team not found');
          }
          if (resp.status === 409) {
            const body = await parseJson(resp).catch(() => ({}));
            throw new GoogleGroupSyncConflict(body.detail ?? 'google group sync conflict');
          }
          if (resp.status === 503) {
            const body = await parseJson(resp).catch(() => ({}));
            if (body?.detail === 'google groups not configured') {
              throw new GoogleGroupsNotConfigured(body.detail);
            }
          }
          throw new DirectoryUnavailable(`directory returned ${resp.status}`);
        },
      );
    },

    getChannelTeams(guildId, channelId) {
      return getByPath(
        `/channels/${encodeURIComponent(guildId)}/${encodeURIComponent(channelId)}/teams`,
      );
    },

    async replaceChannelTeams(guildId, channelId, teamIds) {
      return send(
        `/channels/${encodeURIComponent(guildId)}/${encodeURIComponent(channelId)}/teams`,
        { method: 'PUT', body: JSON.stringify({ team_ids: teamIds }) },
        async (resp, parseJson) => {
          if (resp.status === 200) return parseJson(resp);
          if (resp.status === 400) {
            const body = await parseJson(resp).catch(() => ({}));
            throw new ChannelTeamsInvalid(body.detail ?? 'invalid channel teams');
          }
          throw new DirectoryUnavailable(`directory returned ${resp.status}`);
        },
      );
    },

    async appendChannelTeams(guildId, channelId, teamIds) {
      return send(
        `/channels/${encodeURIComponent(guildId)}/${encodeURIComponent(channelId)}/teams/append`,
        { method: 'POST', body: JSON.stringify({ team_ids: teamIds }) },
        async (resp, parseJson) => {
          if (resp.status === 200) return parseJson(resp);
          if (resp.status === 400) {
            const body = await parseJson(resp).catch(() => ({}));
            throw new ChannelTeamsInvalid(body.detail ?? 'invalid channel teams');
          }
          throw new DirectoryUnavailable(`directory returned ${resp.status}`);
        },
      );
    },

    async clearChannelTeams(guildId, channelId) {
      return send(
        `/channels/${encodeURIComponent(guildId)}/${encodeURIComponent(channelId)}/teams`,
        { method: 'DELETE' },
        async (resp) => {
          if (resp.status === 204 || resp.ok) return;
          throw new DirectoryUnavailable(`directory returned ${resp.status}`);
        },
      );
    },
  };
}
