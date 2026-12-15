import { DirectoryUnavailable } from '../clients/directoryClient.js';
import { defineCommand } from '../defineCommand.js';

const options = [
  { name: 'user', type: 'user', required: true, description: 'Linked Discord member' },
  {
    name: 'department',
    type: 'string',
    required: true,
    description: 'Hiring department UUID from the website',
  },
  {
    name: 'permission',
    type: 'string',
    required: true,
    description: 'Permission for this department',
    choices: [
      { name: 'Review applications', value: 'review' },
      { name: 'Manage postings', value: 'manage_postings' },
    ],
  },
];
const reply = (content) => ({ content, ephemeral: true });

async function change({ principal, ctx, options, subcommand }) {
  if (
    !options.user?.id ||
    !['review', 'manage_postings'].includes(options.permission) ||
    !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(options.department)
  )
    return reply('Choose a linked member, a department UUID and a valid permission.');
  const grant = subcommand === 'grant';
  try {
    const target = await ctx.directory.getPersonByDiscordId(options.user.id);
    if (!target) return reply('That Discord account has no Misty link.');
    const result = await ctx.directory.changeRecruitmentAccess({
      requesterId: principal.person.id,
      personId: target.id,
      departmentId: options.department,
      permission: options.permission,
      grant,
    });
    if (result === 'REFUSED')
      return reply('Misty refused the change. Check the account and bot permissions.');
    if (result === 'UNCHANGED') return reply('The permission was already set that way.');
    return reply(grant ? 'Department permission granted.' : 'Department permission revoked.');
  } catch (error) {
    if (error instanceof DirectoryUnavailable) return reply('Misty could not confirm the change.');
    throw error;
  }
}

export default defineCommand({
  name: 'recruitment-access',
  description: 'Manage MISTMatch permissions for one hiring department',
  auth: 'superuser',
  subcommands: [
    { name: 'grant', description: 'Grant a department permission', options, handler: change },
    { name: 'revoke', description: 'Revoke a department permission', options, handler: change },
  ],
  async handler(intent) {
    const sub = this.subcommands.find(({ name }) => name === intent.subcommand);
    return sub ? sub.handler(intent) : reply('Choose grant or revoke.');
  },
});
