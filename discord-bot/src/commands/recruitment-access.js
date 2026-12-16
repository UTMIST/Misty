import { DirectoryUnavailable } from '../clients/directoryClient.js';
import { defineCommand } from '../defineCommand.js';
import { renderRecruitmentAccess } from '../messages/recruitmentAccess.js';
import { AUTOCOMPLETE_TIMEOUT_MS } from './teamAutocomplete.js';

export function validDepartment(id) {
  return (
    typeof id === 'string' &&
    /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(id)
  );
}

const optionsFor = (grant) => [
  { name: 'user', type: 'user', required: true, description: 'Linked Discord member' },
  {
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
        .filter((role) => validDepartment(role.department_id))
        .map(({ team_slug, department_id }) => ({
          name: `${team_slug.slice(0, 60)} · ${department_id}`,
          value: department_id,
        }));
    },
  },
];

async function change({ principal, ctx, options, subcommand }) {
  if (
    !['grant', 'revoke'].includes(subcommand) ||
    !options.user?.id ||
    !validDepartment(options.department)
  )
    return renderRecruitmentAccess('INVALID');
  let target;
  try {
    // The helper revalidates the mention and pins its directory ID before dispatch.
    target = options.user.personId
      ? { id: options.user.personId }
      : await ctx.directory.getPersonByDiscordId(options.user.id);
  } catch (error) {
    if (error instanceof DirectoryUnavailable) return renderRecruitmentAccess('DIRECTORY_DOWN');
    throw error;
  }
  if (!target) return renderRecruitmentAccess('UNLINKED');
  try {
    const result = await ctx.directory.changeRecruitmentAccess({
      requesterId: principal.person.id,
      personId: target.id,
      departmentId: options.department,
      grant: subcommand === 'grant',
    });
    return renderRecruitmentAccess(result, subcommand);
  } catch (error) {
    if (error instanceof DirectoryUnavailable) return renderRecruitmentAccess('UNCONFIRMED');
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
      options: optionsFor(true),
      handler: change,
    },
    {
      name: 'revoke',
      description: 'Revoke the department role',
      options: optionsFor(false),
      handler: change,
    },
  ],
  handler: change,
});
