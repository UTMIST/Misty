import { DirectoryUnavailable } from '../clients/directoryClient.js';
import { defineCommand } from '../defineCommand.js';
import {
  renderRecruitmentAccess,
  renderRecruitmentRecipients,
} from '../messages/recruitmentAccess.js';
import { AUTOCOMPLETE_TIMEOUT_MS } from './teamAutocomplete.js';

export function validUuid(id) {
  return (
    typeof id === 'string' &&
    /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(id)
  );
}

const department = (grant) => ({
  name: 'department',
  type: 'string',
  required: true,
  description: 'Choose a hiring department by owning team or website UUID',
  async autocomplete({ typed, principal, ctx }) {
    const roles = await ctx.directory.listManageableRecruitmentRoles({
      requesterId: principal.person.id,
      query: typed.slice(0, 64),
      grant,
      signal: AbortSignal.timeout(AUTOCOMPLETE_TIMEOUT_MS),
    });
    return roles
      .filter((role) => validUuid(role.department_id))
      .map(({ team_slug, department_id }) => ({
        name: `${team_slug.slice(0, 60)} · ${department_id}`,
        value: department_id,
      }));
  },
});

async function recipients({ principal, ctx, options }, query, signal) {
  if (!validUuid(options.department)) return [];
  const rows = await ctx.directory.listRecruitmentRecipients({
    requesterId: principal.person.id,
    departmentId: options.department,
    query: query.slice(0, 64),
    signal,
  });
  if (rows.some((row) => !validUuid(row.person_id)))
    throw new DirectoryUnavailable('Invalid Misty ID');
  return rows;
}

async function list(input) {
  if (!validUuid(input.options.department)) return renderRecruitmentAccess('INVALID');
  try {
    return renderRecruitmentRecipients(await recipients(input, input.options.query ?? ''));
  } catch (error) {
    if (error instanceof DirectoryUnavailable) return renderRecruitmentAccess('LIST_UNAVAILABLE');
    throw error;
  }
}

async function change({ principal, ctx, options, subcommand }) {
  const grant = subcommand === 'grant';
  if (
    !['grant', 'revoke'].includes(subcommand) ||
    !validUuid(options.department) ||
    (grant ? !options.user?.id : !validUuid(options.recipient))
  )
    return renderRecruitmentAccess('INVALID');
  // A Discord link can disappear or move. Only a new grant follows that link.
  let personId = options.recipient;
  if (grant) {
    try {
      // The helper binds the linked identity at the private confirmation.
      const target = options.user.personId
        ? { id: options.user.personId }
        : await ctx.directory.getPersonByDiscordId(options.user.id);
      if (!target) return renderRecruitmentAccess('UNLINKED');
      personId = target.id;
    } catch (error) {
      if (error instanceof DirectoryUnavailable) return renderRecruitmentAccess('DIRECTORY_DOWN');
      throw error;
    }
  }
  try {
    const result = await ctx.directory.changeRecruitmentAccess({
      requesterId: principal.person.id,
      personId,
      departmentId: options.department,
      grant,
    });
    return renderRecruitmentAccess(result, subcommand);
  } catch (error) {
    if (error instanceof DirectoryUnavailable && !ctx.propagateWriteErrors)
      return renderRecruitmentAccess('UNCONFIRMED');
    throw error;
  }
}

export default defineCommand({
  name: 'recruitment-access',
  description: 'Manage posting and applicant review access for a hiring department',
  auth: 'admin',
  subcommands: [
    {
      name: 'grant',
      description: 'Grant the department role',
      options: [
        { name: 'user', type: 'user', required: true, description: 'Linked Discord member' },
        department(true),
      ],
      handler: change,
    },
    {
      name: 'list',
      description: 'Privately list current recruitment grants in a department',
      options: [
        department(false),
        { name: 'query', type: 'string', description: 'Filter by name or Misty person ID' },
      ],
      handler: list,
    },
    {
      name: 'revoke',
      description: 'Revoke the department role',
      options: [
        department(false),
        {
          name: 'recipient',
          type: 'string',
          required: true,
          description:
            'Choose an existing grant by name or Misty person ID after selecting a department',
          async autocomplete(input) {
            const rows = await recipients(
              input,
              input.typed,
              AbortSignal.timeout(AUTOCOMPLETE_TIMEOUT_MS),
            );
            return rows.map(({ display_name, person_id }) => ({
              name: `${display_name.replace(/\s+/g, ' ').slice(0, 60)} · ${person_id}`,
              value: person_id,
            }));
          },
        },
      ],
      handler: change,
    },
  ],
  handler: (input) => (input.subcommand === 'list' ? list(input) : change(input)),
});
