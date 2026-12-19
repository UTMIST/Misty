import { isDeepStrictEqual } from 'node:util';
import { MAX_HELPER_ACTIONS } from './helperActions.js';
import { collectionLabel } from './commands/cms-assign-team.js';
import { validUuid } from './commands/recruitment-access.js';

const RECRUITMENT_ROLE_LIMIT = 25;

// Expose two fixed tools within /chat's 32-definition limit. Each operation
// uses the same command authorization. Only confirmed changes reach a write handler.
export function createWebsiteAccessTools(commandTool) {
  return ['cms', 'recruitment'].map((domain) => {
    const cms = domain === 'cms';
    const field = cms ? 'role' : 'department';
    const search = commandTool([domain + '-access'], 'search');
    const operations = new Map([
      ['grant', commandTool([domain + '-access', 'grant', true], 'access')],
      ['revoke', commandTool([domain + '-access', 'revoke', true], 'access')],
      ['assign_team', commandTool([domain + '-assign-team', null, true], 'access')],
    ]);
    if (!cms) operations.set('list', commandTool(['recruitment-access', 'list'], 'access'));
    return {
      terminal: true,
      definition: {
        name: domain + '_access',
        description: [
          cms
            ? 'Manage website CMS collection roles (including the separate analytics role).'
            : 'Manage one hiring department role covering BOTH posting and applicant review. Never use this for CMS content.',
          cms
            ? 'To find CMS collections use action search with an optional partial collection label or role ID in query.'
            : 'To find recruitment departments use action search with an optional partial owning team slug or department UUID in query.',
          'Search uses only action and optional query. Omit query to list manageable matches. Results go privately to the user. For uncertain targets, search first and let the user specify an exact choice in a new request.',
          cms
            ? 'Use grant or revoke with role and user for a linked member.'
            : 'Use grant with department and user. To remove access, use revoke with department and the explicit Misty recipient UUID. If missing, use list with department and optional query to privately show current grants. Ask for the person UUID in a new request. Never revoke by Discord mention. Ask for separate requests to change ownership and grant or revoke access in the same department.',
          'Use assign_team with the exact role or department and team to register or transfer ownership (superuser only).',
          `Use one call per member and role, all together, up to ${MAX_HELPER_ACTIONS} changes. Ask to split larger requests. Never propose a subset. Finish document lookups first.`,
          'Never guess IDs or promote someone. Ask for clarification if details are missing. Each write needs private confirmation.',
        ].join(' '),
        input_schema: {
          type: 'object',
          additionalProperties: false,
          required: ['action'],
          properties: {
            action: { type: 'string', enum: ['search', ...operations.keys()] },
            query: search.definition.input_schema.properties.query,
            [field]: {
              type: 'string',
              minLength: 1,
              maxLength: 64,
              description: cms
                ? 'Exact CMS role ID or collection label, e.g. website-pages, Projects, Events, Site Settings.'
                : 'Website department UUID from the current message. List, grant and revoke also accept a unique exact owning team slug.',
            },
            user: {
              type: 'string',
              pattern: '^[0-9]{1,20}$',
              description:
                (cms ? 'Grant/revoke' : 'Grant') +
                ' only. Discord ID from an explicit user mention in the current message.',
            },
            ...(!cms && {
              recipient: {
                type: 'string',
                minLength: 36,
                maxLength: 36,
                description:
                  'Revoke only. Misty person UUID explicitly supplied in the current message.',
              },
            }),
            team: {
              type: 'string',
              pattern: '^[a-z0-9_.]+$',
              maxLength: 100,
              description: 'Ownership only. Active Misty team slug.',
            },
          },
        },
      },
      async run(input, context) {
        if (input?.action === 'search') {
          const { action: _action, ...filters } = input;
          return search.run(filters, context);
        }
        const operation = operations.get(input?.action);
        if (!cms && input?.action === 'list') {
          const { action: _action, ...filters } = input;
          if (filters.query?.length > 64 || filters.department?.length > 64)
            return { is_error: true, content: { error: 'Use at most 64 characters per filter.' } };
          return operation.run(filters, context);
        }
        const owner = input?.action === 'assign_team';
        const revokeGrant = !cms && input?.action === 'revoke';
        const target = owner ? 'team' : revokeGrant ? 'recipient' : 'user';
        const expected = ['action', field, target];
        if (
          !operation ||
          Array.isArray(input) ||
          Object.keys(input).length !== expected.length ||
          !expected.every((k) => Object.hasOwn(input, k) && typeof input[k] === 'string') ||
          !input[field].trim() ||
          input[field].length > 64 ||
          (owner && (input.team.length > 100 || !/^[a-z0-9_.]+$/.test(input.team))) ||
          (target === 'user' && !context.request?.mentionsUser?.(input.user)) ||
          (revokeGrant &&
            (!validUuid(input.recipient) ||
              !context.request?.includesUuid?.(input.recipient.toLowerCase())))
        ) {
          return {
            is_error: true,
            content: {
              error: revokeGrant
                ? 'List recruitment grants and ask for the original Misty person UUID in a new request.'
                : 'Include an exact role or department and a current user mention or an owning team slug.',
            },
          };
        }
        const args = {
          [cms && owner ? 'collection' : field]: input[field].trim(),
          [target]: input[target],
        };
        return operation.run(args, context);
      },
    };
  });
}

// Match only complete IDs or labels. No candidate or lookup response is ever
// included in tool results sent back to the model.
function unique(matches) {
  if (matches.length !== 1) throw new Error('Missing or ambiguous role');
  return matches[0];
}

async function resolveRole(
  { directory, requesterId, request, commandName, subcommand, options },
  lookupIds,
  signal,
) {
  const grant = subcommand === 'grant';
  if (commandName.startsWith('cms-')) {
    const selected = (options.role ?? options.collection).toLowerCase();
    const roles = subcommand
      ? await directory.listManageableCmsRoles({ requesterId, query: '', grant, signal })
      : await directory.listCmsRoleOptions({ requesterId, signal });
    const role = unique(
      roles.filter((id) => id === selected || collectionLabel(id).toLowerCase() === selected),
    );
    return { id: role, label: collectionLabel(role) };
  }
  const query = options.department.toLowerCase();
  const uuid = validUuid(query);
  if (uuid && !request.includesUuid(query)) throw new Error('Missing department UUID');
  if (!subcommand) {
    if (!uuid) throw new Error('A website UUID is required for registration');
    return { id: query };
  }
  if (!uuid && !/^[a-z0-9_.]+$/.test(query)) throw new Error('Invalid owning team');
  const roles = await directory.listManageableRecruitmentRoles({
    requesterId,
    query,
    grant,
    signal,
  });
  // A full picker page cannot prove a slug is unique.
  if (!uuid) {
    if (roles.length >= RECRUITMENT_ROLE_LIMIT) throw new Error('Use a department UUID');
    lookupIds.clear();
    for (const row of roles) lookupIds.add(row.department_id.toLowerCase());
  }
  const role = unique(
    roles.filter((item) => (uuid ? item.department_id === query : item.team_slug === query)),
  );
  if (!validUuid(role.department_id) || !role.team_slug) throw new Error('Invalid role');
  return { id: role.department_id, label: role.team_slug };
}

async function snapshot(input, lookupIds, signal) {
  const { options, directory, subcommand } = input;
  const role = await resolveRole(input, lookupIds, signal);
  if (!subcommand) {
    const team = await directory.getTeamBySlug(options.team);
    if (!team?.id || team.active !== true || team.slug !== options.team)
      throw new Error('Team unavailable');
    return { role, team: { id: team.id, label: team.label, slug: team.slug } };
  }
  if (subcommand === 'list') return { role };
  if (options.recipient) {
    const id = options.recipient.toLowerCase();
    const grants = await directory.listRecruitmentRecipients({
      requesterId: input.requesterId,
      departmentId: role.id,
      query: id,
      signal,
    });
    const grant = unique(grants.filter((row) => row.person_id === id && row.display_name));
    return { role, member: { id, display_name: grant.display_name } };
  }
  const member = await directory.getPersonByDiscordId(options.user.id);
  if (!member?.id || !member.display_name || (subcommand === 'grant' && member.active !== true))
    throw new Error('Member unavailable');
  return {
    role,
    member: { id: member.id, display_name: member.display_name, active: member.active },
  };
}

export async function prepareWebsiteAccess(input) {
  // Keep the current search page private and separate from the pinned role.
  // A transfer may change the page without changing the selected department.
  const lookupIds = new Set();
  const original = await snapshot(input, lookupIds, input.signal);
  const { member, team, role } = original;
  const { commandName, subcommand, options } = input;
  const cms = commandName.startsWith('cms-');
  const lookupTeam = !cms && !validUuid(options.department) ? role.label : undefined;
  const field = cms ? (subcommand ? 'role' : 'collection') : 'department';
  let dispatched = false;
  const notes = [];
  if (role.label) notes.push(cms ? 'Website role · ' + role.label : 'Owning team · ' + role.label);
  if (!cms && member) notes.push('This changes both posting and applicant review access.');
  if (options.recipient) notes.push('Revoke the grant held by ' + member.display_name + '.');
  if (team) notes.push('Existing member grants will be retained.');
  return {
    member,
    team,
    notes,
    target: Object.freeze({
      key: JSON.stringify([commandName, role.id, member?.id]),
      ...(!cms && {
        departmentId: role.id.toLowerCase(),
        assignedTeam: team?.slug,
        lookupTeam,
        fillsLookup(transfers) {
          if (!lookupTeam) return false;
          const projected = new Set(lookupIds);
          // Team Tracking matches substrings in both slugs and UUIDs.
          for (const { departmentId, assignedTeam } of transfers) {
            if (assignedTeam.includes(lookupTeam) || departmentId.includes(lookupTeam))
              projected.add(departmentId);
          }
          return projected.size >= RECRUITMENT_ROLE_LIMIT;
        },
      }),
    }),
    options: Object.freeze({
      ...options,
      [field]: role.id,
      ...(options.user && { user: Object.freeze({ id: options.user.id, personId: member.id }) }),
      ...(options.recipient && { recipient: member.id }),
    }),
    onDispatched() {
      dispatched = true;
    },
    async check() {
      // A successful revoke removes its own picker row. Recheck management
      // authority for the receipt without requiring the removed grant.
      const matches =
        dispatched && options.recipient
          ? isDeepStrictEqual(role, await resolveRole(input, lookupIds))
          : isDeepStrictEqual(original, await snapshot(input, lookupIds));
      if (!matches)
        throw new Error('The role, recipient or team changed. Ask again for a new preview.');
    },
  };
}
