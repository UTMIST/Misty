import { DirectoryUnavailable } from '../clients/directoryClient.js';
import { defineCommand } from '../defineCommand.js';
import { renderComputeAccess, renderComputeStatus } from '../messages/computeAccess.js';
import { validUuid } from './recruitment-access.js';

// A compute member may have no Discord link, so a Misty person ID also identifies them.
const target = [
  { name: 'user', type: 'user', description: 'Linked Discord member' },
  {
    name: 'person',
    type: 'string',
    description: 'Misty person ID, as shown by rain members on the compute host',
  },
];

async function run({ options, principal, ctx, subcommand }) {
  const ban = subcommand === 'ban';
  if (
    !['ban', 'unban', 'status'].includes(subcommand) ||
    Boolean(options.user?.id) === Boolean(options.person) ||
    (options.person && !validUuid(options.person)) ||
    (ban && !options.reason?.trim())
  )
    return renderComputeAccess('INVALID');
  let personId = options.person?.toLowerCase();
  try {
    if (!personId) {
      const linked = await ctx.directory.getPersonByDiscordId(options.user.id);
      if (!linked) return renderComputeAccess('UNLINKED');
      personId = linked.id;
    }
    if (subcommand === 'status')
      return renderComputeStatus(await ctx.directory.getComputeAccess(personId));
  } catch (error) {
    if (error instanceof DirectoryUnavailable) return renderComputeAccess('DIRECTORY_DOWN');
    throw error;
  }
  try {
    const result = await ctx.directory.changeComputeBan({
      requesterId: principal.person.id,
      personId,
      banned: ban,
      reason: options.reason?.trim(),
      days: Number(options.length) || undefined,
    });
    return renderComputeAccess(result, subcommand);
  } catch (error) {
    if (error instanceof DirectoryUnavailable) return renderComputeAccess('UNCONFIRMED');
    throw error;
  }
}

export default defineCommand({
  name: 'compute-access',
  description: 'Ban or unban a member from UTMIST compute',
  auth: 'admin',
  subcommands: [
    {
      name: 'ban',
      description: 'Remove a member’s compute access without retiring their Misty account',
      options: [
        {
          name: 'reason',
          type: 'string',
          required: true,
          maxLength: 200,
          description: 'Why, for the record and for other admins',
        },
        ...target,
        {
          name: 'length',
          type: 'string',
          description: 'How long the ban lasts. Leave empty to ban until lifted',
          choices: [
            { name: '1 day', value: '1' },
            { name: '7 days', value: '7' },
            { name: '30 days', value: '30' },
          ],
        },
      ],
      handler: run,
    },
    { name: 'unban', description: 'Lift a compute ban', options: target, handler: run },
    {
      name: 'status',
      description: 'Privately show whether a member is banned from compute',
      options: target,
      handler: run,
    },
  ],
  handler: run,
});
