import { checkOnce } from './helperChecks.js';
import { collectionLabel } from './commands/cms-assign-team.js';
import { validUuid } from './commands/recruitment-access.js';
import { renderRecruitmentRecipients } from './messages/recruitmentAccess.js';
import { renderDirectoryMatches, renderSearchSummary } from './messages/helperActions.js';

export const queryOption = {
  name: 'query',
  type: 'string',
  maxLength: 64,
  description: 'Optional case-insensitive search text. Use only for a private, read-only search.',
};

// Only compare whole names. Keep short acronyms, numbers and identifiers exact.
function canSuggest(value) {
  return /^[\p{L} ._-]{4,64}$/u.test(value) && (value.match(/\p{L}/gu)?.length ?? 0) >= 4;
}

// One insertion, deletion, substitution or swap of adjacent characters.
function nearby(query, value) {
  if (!canSuggest(query)) return false;
  const name = value.toLowerCase();
  if (!canSuggest(name)) return false;
  const a = [...query];
  const b = [...name];
  if (Math.abs(a.length - b.length) > 1) return false;
  let i = 0;
  while (i < a.length && a[i] === b[i]) i++;
  if (a.length !== b.length) {
    const [shorter, longer] = a.length < b.length ? [a, b] : [b, a];
    return shorter.slice(i).join('') === longer.slice(i + 1).join('');
  }
  return (
    i < a.length &&
    (a.slice(i + 1).join('') === b.slice(i + 1).join('') ||
      (a[i] === b[i + 1] &&
        a[i + 1] === b[i] &&
        a.slice(i + 2).join('') === b.slice(i + 2).join('')))
  );
}

export async function suggestMembershipTeam(directory, spelling, checks = new Map()) {
  const query = spelling.trim().toLowerCase();
  if (!canSuggest(query)) return null;
  const teams = await checkOnce(checks, 'active-teams-for-spelling', () =>
    directory.listTeams({ activeOnly: true }),
  );
  const active = teams.filter((t) => t.active === true && t.id && t.slug && t.label);
  const exact = active.filter((t) => t.slug === query || t.label.toLowerCase() === query);
  if (exact.length) return exact.length === 1 ? exact[0] : null;
  const close = active.filter((t) => nearby(query, t.slug) || nearby(query, t.label));
  if (close.length !== 1) return null;
  // A different team containing the supplied text also makes this ambiguous.
  if (
    active.some(
      (t) =>
        t.id !== close[0].id && (t.slug.includes(query) || t.label.toLowerCase().includes(query)),
    )
  )
    return null;
  return close[0];
}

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
          .filter((team) => !activeOnly || team.active !== false)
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
        return roles.map((id) => ({ label: collectionLabel(id), id }));
      }
      case 'recruitment-access': {
        if (!/^[a-z0-9_. -]*$/.test(query)) return [];
        const lookup = (term) =>
          directory.listManageableRecruitmentRoles({
            requesterId,
            query: term,
            grant: false,
          });
        let roles = await lookup(query);
        // The server supports literal fragments. On a miss, check one scoped
        // picker page for misspelled owner slugs. Never correct a department ID.
        if (!roles.length && canSuggest(query)) roles = await lookup('');
        return roles
          .filter(({ department_id }) => validUuid(department_id))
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
    if (commandName === 'recruitment-access' && options.department) {
      const rows = await directory.listRecruitmentRecipients({
        requesterId,
        departmentId: options.department,
        query,
      });
      if (rows.some((row) => !validUuid(row.person_id))) throw new Error('Invalid recipient ID');
      return renderRecruitmentRecipients(rows).content;
    }
    const candidates = await read();
    const literal = candidates.filter(({ label, id }) => matches(label) || matches(id));
    const rows =
      literal.length && !options.clarify
        ? literal
        : candidates.filter(
            ({ label, id }) =>
              matches(label) ||
              matches(id) ||
              nearby(query, label) ||
              (commandName !== 'recruitment-access' && nearby(query, id)),
          );

    // The team endpoint is unordered. Rank exact matches before the display
    // limit and make a reordered response safe to compare at delivery.
    rows.sort(
      (a, b) =>
        Number(exact(b)) - Number(exact(a)) ||
        a.label.localeCompare(b.label) ||
        a.id.localeCompare(b.id),
    );
    return renderDirectoryMatches(commandName, rows, {
      suggested: !literal.length && rows.length > 0,
      clarify: options.clarify === true,
    });
  };
  let result;
  return {
    summary: options.department
      ? 'Private recruitment grants · ' + options.department
      : renderSearchSummary(commandName, query),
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
