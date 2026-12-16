import { collectionLabel } from './commands/cms-assign-team.js';
import { validDepartment } from './commands/recruitment-access.js';
import { renderDirectoryMatches, renderSearchSummary } from './messages/helperActions.js';

export const queryOption = {
  name: 'query',
  type: 'string',
  maxLength: 64,
  description: 'Optional case-insensitive search text. Use only for a private, read-only search.',
};

// The command policy binds requesterId before any directory lookup. Only select
// the identifier and label needed to choose an exact target.
export function createDirectorySearch(commandName, options, requesterId, directory) {
  const query = options.query?.trim().toLowerCase() ?? '';
  const matches = (value) => value.toLowerCase().includes(query);
  const read = async () => {
    switch (commandName) {
      case 'team': {
        const activeOnly = options.active_only ?? true;
        const teams = await directory.listTeams({ activeOnly });
        return teams
          .filter(
            (team) =>
              (!activeOnly || team.active !== false) && (matches(team.label) || matches(team.slug)),
          )
          .map((team) => ({ label: team.label, id: team.slug }));
      }
      case 'cms-access': {
        // The directory filters by ID, so match display labels such as Projects
        // locally over the caller's scoped role list. Include revocable roles.
        const roles = await directory.listManageableCmsRoles({
          requesterId,
          query: '',
          grant: false,
        });
        return roles
          .map((id) => ({ label: collectionLabel(id), id }))
          .filter(({ label, id }) => matches(label) || matches(id));
      }
      case 'recruitment-access': {
        if (!/^[a-z0-9_. -]*$/.test(query)) return [];
        const roles = await directory.listManageableRecruitmentRoles({
          requesterId,
          query,
          grant: false,
        });
        return roles
          .filter(
            ({ department_id, team_slug }) =>
              validDepartment(department_id) && (matches(department_id) || matches(team_slug)),
          )
          .map(({ department_id, team_slug }) => ({ label: team_slug, id: department_id }));
      }
      default:
        throw new Error('Unknown directory search');
    }
  };

  // Execute only once the requester opens the private result. Re-read before
  // every delivery so a membership change cannot expose stale search results.
  const exact = ({ label, id }) => label.toLowerCase() === query || id.toLowerCase() === query;
  const render = async () => {
    const rows = await read();
    // The team endpoint is unordered. Rank exact matches before the display
    // limit and make a reordered response safe to compare at delivery.
    rows.sort(
      (a, b) =>
        Number(exact(b)) - Number(exact(a)) ||
        a.label.localeCompare(b.label) ||
        a.id.localeCompare(b.id),
    );
    return renderDirectoryMatches(commandName, rows);
  };
  let result;
  return {
    summary: renderSearchSummary(commandName, query),
    async execute() {
      result = await render();
      return { content: result, ephemeral: true };
    },
    async check() {
      if (result !== undefined && (await render()) !== result)
        throw new Error('Directory results changed. Search again.');
    },
  };
}
