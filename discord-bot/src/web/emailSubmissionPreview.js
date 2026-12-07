// Persona selection is a playground feature, never proof of archive ownership.
// This fake has no HTTP client, catalog access, or production state.
const PAGE_SIZE = 10;

export function createEmailSubmissionPreview() {
  const byPerson = new Map();

  function getItems(personId) {
    if (!byPerson.has(personId)) {
      byPerson.set(personId, [
        {
          submission_id: '00000000-0000-4000-8000-000000000001',
          received_at: '2026-11-27T04:00:00Z',
          subject: '[Playground Preview] Sample Forwarded Email',
          status: 'accepted',
          persistence_status: 'saved',
          search_status: 'indexed',
          doc_url: null,
          omitted_attachment_count: 0,
          truncated: false,
          version: 1,
          audience_team_ids: [],
          audience_team_labels: [],
          confirmed_audience: {
            private_to_submitter: true,
            submitter_active: true,
            teams: [],
          },
        },
      ]);
    }
    return byPerson.get(personId);
  }

  return {
    async list({ personId, includeRemoved = false, page = 1 }) {
      const items = getItems(personId).filter(
        (item) => includeRemoved || (item.search_status !== 'removed' && item.status !== 'removed'),
      );
      const total = items.length;
      const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
      const safePage = Number.isInteger(page) && page >= 1 ? Math.min(page, totalPages) : 1;
      const start = (safePage - 1) * PAGE_SIZE;
      return {
        outcome: 'LISTED',
        submissions: items.slice(start, start + PAGE_SIZE),
        total,
        page: safePage,
        totalPages,
        pageSize: PAGE_SIZE,
      };
    },

    async status({ submissionId, personId }) {
      const item = getItems(personId).find((s) => s.submission_id === submissionId);
      return item ? { outcome: 'FOUND', submission: item } : { outcome: 'NOT_FOUND' };
    },

    async share({ submissionId, teamSlugs, replace = false, personId }) {
      const item = getItems(personId).find((s) => s.submission_id === submissionId);
      if (!item) return { outcome: 'NOT_FOUND' };
      const slugs = [...new Set((teamSlugs ?? []).map((s) => s.trim()).filter(Boolean))];
      if (slugs.length === 0) return { outcome: 'EMPTY_TEAMS' };
      const existing = replace ? [] : item.confirmed_audience.teams;
      const merged = [...existing];
      for (const slug of slugs) {
        if (!merged.some((t) => t.label.toLowerCase() === slug.toLowerCase())) {
          merged.push({ team_id: `preview-${slug.toLowerCase()}`, label: slug });
        }
      }
      item.version += 1;
      item.audience_team_ids = merged.map((t) => t.team_id);
      item.audience_team_labels = merged.map((t) => t.label);
      item.confirmed_audience = {
        private_to_submitter: merged.length === 0,
        submitter_active: true,
        teams: merged,
      };
      return { outcome: 'SHARED', submission: item };
    },

    async unshare({ submissionId, teamSlug, personId }) {
      const item = getItems(personId).find((s) => s.submission_id === submissionId);
      if (!item) return { outcome: 'NOT_FOUND' };
      let removedLabel = null;
      if (typeof teamSlug === 'string' && teamSlug.trim()) {
        const needle = teamSlug.trim().toLowerCase();
        const match = item.confirmed_audience.teams.find(
          (t) => t.team_id.toLowerCase() === needle || t.label.toLowerCase() === needle,
        );
        if (!match) return { outcome: 'TEAM_NOT_FOUND', slug: needle };
        removedLabel = match.label;
        item.confirmed_audience.teams = item.confirmed_audience.teams.filter((t) => t !== match);
      } else {
        item.confirmed_audience.teams = [];
      }
      item.version += 1;
      item.audience_team_ids = item.confirmed_audience.teams.map((t) => t.team_id);
      item.audience_team_labels = item.confirmed_audience.teams.map((t) => t.label);
      item.confirmed_audience.private_to_submitter = item.confirmed_audience.teams.length === 0;
      return { outcome: 'UNSHARED', submission: item, clearedAll: !removedLabel, removedLabel };
    },

    async remove({ submissionId, personId }) {
      const item = getItems(personId).find((s) => s.submission_id === submissionId);
      if (!item) return { outcome: 'NOT_FOUND' };
      item.status = 'removed';
      item.persistence_status = 'removed';
      item.search_status = 'removed';
      item.doc_url = null;
      return { outcome: 'REMOVED', submission: item };
    },
  };
}
