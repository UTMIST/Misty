import { isDeepStrictEqual } from 'node:util';
import { MAX_HELPER_ACTIONS } from './helperActions.js';
import { collectionLabel } from './commands/cms-assign-team.js';
import { validDepartment } from './commands/recruitment-access.js';

// Expose two fixed tools within /chat's 32-definition limit. Each operation
// still goes through the same authorization, confirmation and slash handler.
export function createWebsiteAccessTools(commandTool) {
  return ['cms', 'recruitment'].map((domain) => {
    const cms = domain === 'cms';
    const field = cms ? 'role' : 'department';
    const operations = new Map([
      ['grant', commandTool(domain + '-access', 'grant')],
      ['revoke', commandTool(domain + '-access', 'revoke')],
      ['assign_team', commandTool(domain + '-assign-team', null)],
    ]);
    return {
      terminal: true,
      definition: {
        name: domain + '_access',
        description: [
          cms
            ? 'Manage website CMS collection roles (including the separate analytics role).'
            : 'Manage one hiring department role covering BOTH posting and applicant review. Never use this for CMS content.',
          'Use grant (add access) or revoke (remove access) with user for a linked member. Use assign_team with team to register or transfer ownership (superuser only).',
          `Use one call per member and role, all together, up to ${MAX_HELPER_ACTIONS} changes. Ask to split larger requests. Never propose a subset. Finish document lookups first.`,
          'Never guess IDs or promote someone. Ask for clarification if details are missing. Each write needs private confirmation.',
        ].join(' '),
        input_schema: {
          type: 'object',
          additionalProperties: false,
          required: ['action', field],
          properties: {
            action: { type: 'string', enum: [...operations.keys()] },
            [field]: {
              type: 'string',
              minLength: 1,
              maxLength: 64,
              description: cms
                ? 'Exact CMS role ID or collection label, e.g. website-pages, Projects, Events, Site Settings.'
                : 'Website department UUID from the current message. Grant/revoke also accept a unique exact owning team slug.',
            },
            user: {
              type: 'string',
              pattern: '^[0-9]{1,20}$',
              description:
                'Grant/revoke only. Discord ID from an explicit user mention in the current message.',
            },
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
        const operation = operations.get(input?.action);
        const owner = input?.action === 'assign_team';
        const expected = ['action', field, owner ? 'team' : 'user'];
        if (
          !operation ||
          Array.isArray(input) ||
          Object.keys(input).length !== expected.length ||
          !expected.every((k) => Object.hasOwn(input, k) && typeof input[k] === 'string') ||
          !input[field].trim() ||
          input[field].length > 64 ||
          (owner
            ? input.team.length > 100 || !/^[a-z0-9_.]+$/.test(input.team)
            : !context.request?.mentionsUser?.(input.user))
        ) {
          return {
            is_error: true,
            content: {
              error:
                'Include an exact role or department and either a current user mention for grant/revoke or a team slug for assign_team.',
            },
          };
        }
        const args = {
          [cms && owner ? 'collection' : field]: input[field].trim(),
          ...(owner ? { team: input.team } : { user: input.user }),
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
  const uuid = validDepartment(query);
  if (uuid && !request.includesDepartment(query)) throw new Error('Missing department UUID');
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
  if (!uuid && roles.length >= 25) throw new Error('Use a department UUID');
  const role = unique(
    roles.filter((item) => (uuid ? item.department_id === query : item.team_slug === query)),
  );
  if (!validDepartment(role.department_id) || !role.team_slug) throw new Error('Invalid role');
  return { id: role.department_id, label: role.team_slug };
}

async function snapshot(input, signal) {
  const { options, directory, subcommand } = input;
  const role = await resolveRole(input, signal);
  if (!subcommand) {
    const team = await directory.getTeamBySlug(options.team);
    if (!team?.id || team.active !== true || team.slug !== options.team)
      throw new Error('Team unavailable');
    return { role, team: { id: team.id, label: team.label, slug: team.slug } };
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
  const original = await snapshot(input, input.signal);
  const { member, team, role } = original;
  const { commandName, subcommand, options } = input;
  const cms = commandName.startsWith('cms-');
  const field = cms ? (subcommand ? 'role' : 'collection') : 'department';
  const notes = [];
  if (role.label) notes.push(cms ? 'Website role · ' + role.label : 'Owning team · ' + role.label);
  if (!cms && member) notes.push('This changes both posting and applicant review access.');
  if (team) notes.push('Existing member grants will be retained.');
  return {
    member,
    team,
    notes,
    key: JSON.stringify([commandName, role.id, member?.id]),
    options: Object.freeze({
      ...options,
      [field]: role.id,
      ...(member && { user: Object.freeze({ id: options.user.id, personId: member.id }) }),
    }),
    async check() {
      if (!isDeepStrictEqual(original, await snapshot(input)))
        throw new Error('The role, recipient or team changed. Ask again for a new preview.');
    },
  };
}
