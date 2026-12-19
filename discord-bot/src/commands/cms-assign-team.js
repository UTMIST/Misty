import { DirectoryUnavailable } from '../clients/directoryClient.js';
import { defineCommand } from '../defineCommand.js';
import { renderCmsOwnerChange } from '../messages/cmsAccess.js';
import { allTeamsAutocomplete, AUTOCOMPLETE_TIMEOUT_MS } from './teamAutocomplete.js';

const collectionLabels = new Map([
  ['engineering-page', 'Projects'],
  ['website-pages', 'Pages'],
  ['partners', 'Sponsors and Partners'],
]);

export function collectionLabel(role) {
  return (
    collectionLabels.get(role) ??
    role
      .split('-')
      .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
      .join(' ')
  );
}

export default defineCommand({
  name: 'cms-assign-team',
  description: 'Assign or change the Misty team that owns a CMS collection',
  auth: 'superuser',
  options: [
    {
      name: 'collection',
      type: 'string',
      required: true,
      description: 'Payload CMS collection or Site Settings',
      async autocomplete({ typed, principal, ctx }) {
        const roles = await ctx.directory.listCmsRoleOptions({
          requesterId: principal.person.id,
          signal: AbortSignal.timeout(AUTOCOMPLETE_TIMEOUT_MS),
        });
        const query = typed.toLowerCase();
        return roles
          .map((role) => ({ name: collectionLabel(role), value: role }))
          .filter(({ name, value }) => name.toLowerCase().includes(query) || value.includes(query));
      },
    },
    {
      name: 'team',
      type: 'string',
      required: true,
      description: 'Active Misty team that will own the collection',
      autocomplete: allTeamsAutocomplete,
    },
  ],
  async handler({ options, principal, ctx }) {
    const { collection, team } = options;
    if (typeof collection !== 'string' || typeof team !== 'string') {
      return renderCmsOwnerChange('INVALID');
    }
    try {
      const result = await ctx.directory.assignCmsRoleOwner({
        requesterId: principal.person.id,
        roleId: collection,
        teamSlug: team,
      });
      return renderCmsOwnerChange(result, collectionLabel(collection), team);
    } catch (error) {
      if (error instanceof DirectoryUnavailable && !ctx.propagateWriteErrors)
        return renderCmsOwnerChange('UNCONFIRMED');
      throw error;
    }
  },
});
