import { DirectoryUnavailable } from '../clients/directoryClient.js';
import { defineCommand } from '../defineCommand.js';
import { renderCmsAccess } from '../messages/cmsAccess.js';
import { AUTOCOMPLETE_TIMEOUT_MS } from './teamAutocomplete.js';

const optionsFor = (grant) => [
  { name: 'user', type: 'user', required: true, description: 'Linked Discord member' },
  {
    name: 'role',
    type: 'string',
    required: true,
    description: 'Choose a CMS role you can manage',
    async autocomplete({ typed, principal, ctx }) {
      const roles = await ctx.directory.listManageableCmsRoles({
        requesterId: principal.person.id,
        query: typed.slice(0, 64),
        grant,
        signal: AbortSignal.timeout(AUTOCOMPLETE_TIMEOUT_MS),
      });
      return roles.map((role) => ({ name: role, value: role }));
    },
  },
];

async function changeAccess({ options, principal, ctx, subcommand }) {
  const grant = subcommand === 'grant';
  if (!options.user?.id || typeof options.role !== 'string')
    return renderCmsAccess('INVALID', grant);
  let person;
  try {
    // The helper revalidates the mention and pins its directory ID before dispatch.
    person = options.user.personId
      ? { id: options.user.personId }
      : await ctx.directory.getPersonByDiscordId(options.user.id);
  } catch (error) {
    if (error instanceof DirectoryUnavailable) return renderCmsAccess('DIRECTORY_DOWN', grant);
    throw error;
  }
  if (!person) return renderCmsAccess('UNLINKED', grant);

  try {
    const result = await ctx.directory.changeCmsAccess({
      requesterId: principal.person.id,
      personId: person.id,
      roleId: options.role,
      grant,
    });
    return renderCmsAccess(result, grant);
  } catch (error) {
    if (error instanceof DirectoryUnavailable && !ctx.propagateWriteErrors)
      return renderCmsAccess('UNCONFIRMED', grant);
    throw error;
  }
}

export default defineCommand({
  name: 'cms-access',
  description: 'Manage website CMS roles for linked members',
  auth: 'admin',
  subcommands: [
    {
      name: 'grant',
      description: 'Grant a CMS role',
      options: optionsFor(true),
      handler: changeAccess,
    },
    {
      name: 'revoke',
      description: 'Revoke a CMS role',
      options: optionsFor(false),
      handler: changeAccess,
    },
  ],
  async handler(intent) {
    const sub = this.subcommands.find(({ name }) => name === intent.subcommand);
    return sub ? sub.handler(intent) : renderCmsAccess('INVALID', false);
  },
});
