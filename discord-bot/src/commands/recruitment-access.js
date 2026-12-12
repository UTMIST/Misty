import { DirectoryUnavailable } from '../clients/directoryClient.js';
import { defineCommand } from '../defineCommand.js';
import { renderRecruitmentAccess } from '../messages/recruitmentAccess.js';

const options = [
  { name: 'user', type: 'user', required: true, description: 'Linked Discord member' },
  {
    name: 'department',
    type: 'string',
    required: true,
    description: 'Stable department ID from the website, e.g. engineering',
  },
];

async function changeAccess({ options, principal, ctx, subcommand }) {
  const grant = subcommand === 'grant';
  const departmentId = options.department;
  if (
    (!grant && subcommand !== 'revoke') ||
    !options.user?.id ||
    typeof departmentId !== 'string' ||
    departmentId.length > 64 ||
    !/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(departmentId)
  ) {
    return renderRecruitmentAccess('INVALID', grant);
  }
  let target;
  try {
    target = await ctx.directory.getPersonByDiscordId(options.user.id);
  } catch (error) {
    if (error instanceof DirectoryUnavailable)
      return renderRecruitmentAccess('DIRECTORY_DOWN', grant);
    throw error;
  }
  if (!target) return renderRecruitmentAccess('UNLINKED', grant);

  try {
    const result = await ctx.directory.changeRecruitmentAccess({
      requesterId: principal.person.id,
      personId: target.id,
      departmentId,
      grant,
    });
    return renderRecruitmentAccess(result, grant);
  } catch (error) {
    if (error instanceof DirectoryUnavailable) return renderRecruitmentAccess('UNCONFIRMED', grant);
    throw error;
  }
}

export default defineCommand({
  name: 'recruitment-access',
  description: 'Manage department recruitment grants for linked members',
  auth: 'superuser',
  subcommands: [
    { name: 'grant', description: 'Grant department access', options, handler: changeAccess },
    { name: 'revoke', description: 'Revoke department access', options, handler: changeAccess },
  ],
  async handler(intent) {
    return changeAccess(intent);
  },
});
