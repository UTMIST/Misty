import {
  DocBadReference,
  DocConflict,
  DocForbidden,
  DocUnavailable,
} from '../clients/docClient.js';
import { DirectoryUnavailable } from '../clients/directoryClient.js';

// Forwarded-email audience and deletion controls stay strictly human-invoked so
// untrusted email text can never propose widening access or removing archives.
export const llmSafe = false;

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const PAGE_SIZE = 10;

function validSubmissionId(value) {
  const trimmed = typeof value === 'string' ? value.trim() : '';
  return UUID_RE.test(trimmed) ? trimmed.toLowerCase() : null;
}

function slugifyLabel(value) {
  return String(value ?? '')
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '');
}

function recordedTeams(existing) {
  const fromConfirmed = Array.isArray(existing?.confirmed_audience?.teams)
    ? existing.confirmed_audience.teams
    : null;
  const fromRequested = Array.isArray(existing?.requested_audience?.teams)
    ? existing.requested_audience.teams
    : null;
  const list = fromConfirmed ?? fromRequested;
  if (list) {
    return list
      .filter((t) => typeof t?.team_id === 'string' && t.team_id)
      .map((t) => ({
        id: t.team_id,
        label: typeof t.label === 'string' && t.label.trim() ? t.label.trim() : t.team_id,
      }));
  }
  const ids = Array.isArray(existing?.audience_team_ids) ? existing.audience_team_ids : [];
  const labels = Array.isArray(existing?.audience_team_labels) ? existing.audience_team_labels : [];
  return ids.map((tid, idx) => ({
    id: tid,
    label: typeof labels[idx] === 'string' && labels[idx].trim() ? labels[idx].trim() : tid,
  }));
}

function matchRecordedTeamsByLabel(teams, query) {
  const needle = query.trim().toLowerCase();
  const needleSlug = slugifyLabel(needle);
  return teams.filter((team) => {
    const label = team.label.toLowerCase();
    return label === needle || (needleSlug && slugifyLabel(label) === needleSlug);
  });
}

/**
 * Orchestrate submitter-scoped forwarded-email inspection, team sharing,
 * revocation, and permanent removal.
 *
 * @param {object} deps
 * @param {object} deps.docClient
 * @param {object} deps.directory
 */
export function createEmailSubmissionService({ docClient, directory }) {
  async function resolveActiveTeams(slugs) {
    const unique = [...new Set(slugs.map((s) => s.trim().toLowerCase()).filter(Boolean))];
    const teams = [];
    for (const slug of unique) {
      const team = await directory.getTeamBySlug(slug);
      if (!team || team.active === false) {
        return { notFoundSlug: slug };
      }
      teams.push(team);
    }
    return { teams };
  }

  async function list({ personId, includeRemoved = false, page = 1 }) {
    try {
      const items = await docClient.listEmailSubmissions({ onBehalfOf: personId });
      const visible = includeRemoved
        ? items
        : items.filter((item) => item.search_status !== 'removed' && item.status !== 'removed');
      visible.sort((a, b) =>
        String(b.received_at ?? '').localeCompare(String(a.received_at ?? '')),
      );
      const total = visible.length;
      const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
      const requestedPage = Number.isInteger(page) && page >= 1 ? page : 1;
      const currentPage = Math.min(requestedPage, totalPages);
      const start = (currentPage - 1) * PAGE_SIZE;
      return {
        outcome: 'LISTED',
        submissions: visible.slice(start, start + PAGE_SIZE),
        total,
        page: currentPage,
        totalPages,
        pageSize: PAGE_SIZE,
      };
    } catch (e) {
      if (e instanceof DocUnavailable) return { outcome: 'DOC_DOWN' };
      throw e;
    }
  }

  async function status({ submissionId, personId }) {
    const id = validSubmissionId(submissionId);
    if (!id) return { outcome: 'INVALID_ID' };
    try {
      const submission = await docClient.getEmailSubmission(id, { onBehalfOf: personId });
      if (!submission) return { outcome: 'NOT_FOUND' };
      return { outcome: 'FOUND', submission };
    } catch (e) {
      if (e instanceof DocUnavailable) return { outcome: 'DOC_DOWN' };
      throw e;
    }
  }

  async function share({ submissionId, teamSlugs, replace = false, personId }) {
    const id = validSubmissionId(submissionId);
    if (!id) return { outcome: 'INVALID_ID' };
    const cleanSlugs = Array.isArray(teamSlugs)
      ? teamSlugs.filter((s) => typeof s === 'string' && s.trim())
      : [];
    if (cleanSlugs.length === 0) return { outcome: 'EMPTY_TEAMS' };

    try {
      const resolved = await resolveActiveTeams(cleanSlugs);
      if (resolved.notFoundSlug) {
        return { outcome: 'TEAM_NOT_FOUND', slug: resolved.notFoundSlug };
      }
      const existing = await docClient.getEmailSubmission(id, { onBehalfOf: personId });
      if (!existing) return { outcome: 'NOT_FOUND' };

      const targetIds = resolved.teams.map((t) => t.id);
      const expectedVersion = Number.isInteger(existing.version) ? existing.version : undefined;
      const updated = await docClient.updateEmailSubmissionSharing(
        id,
        replace
          ? { teamIds: targetIds, expectedVersion, onBehalfOf: personId }
          : { addTeamIds: targetIds, expectedVersion, onBehalfOf: personId },
      );
      if (!updated) return { outcome: 'NOT_FOUND' };
      return { outcome: 'SHARED', submission: updated };
    } catch (e) {
      if (e instanceof DocBadReference) return { outcome: 'BAD_REFERENCE', detail: e.detail };
      if (e instanceof DocConflict) return { outcome: 'CONFLICT', detail: e.detail };
      if (e instanceof DocForbidden) return { outcome: 'INACTIVE_ACCOUNT' };
      if (e instanceof DirectoryUnavailable) return { outcome: 'DIRECTORY_DOWN' };
      if (e instanceof DocUnavailable) return { outcome: 'DOC_DOWN' };
      throw e;
    }
  }

  async function unshare({ submissionId, teamSlug, personId }) {
    const id = validSubmissionId(submissionId);
    if (!id) return { outcome: 'INVALID_ID' };
    try {
      const existing = await docClient.getEmailSubmission(id, { onBehalfOf: personId });
      if (!existing) return { outcome: 'NOT_FOUND' };

      const expectedVersion = Number.isInteger(existing.version) ? existing.version : undefined;
      let removedLabel = null;
      let requestPayload;

      if (typeof teamSlug === 'string' && teamSlug.trim()) {
        const needle = teamSlug.trim();
        const recorded = recordedTeams(existing);
        const priorIds = Array.isArray(existing.audience_team_ids)
          ? existing.audience_team_ids
          : recorded.map((t) => t.id);
        let target = null;

        // 1. Exact team UUID match against recorded audience.
        if (UUID_RE.test(needle)) {
          const lowerId = needle.toLowerCase();
          target = recorded.find((t) => t.id.toLowerCase() === lowerId) ?? null;
        } else {
          // 2. Prefer exact directory slug so a slug never collides with another team's label.
          const fromDir = await directory.getTeamBySlug(needle.toLowerCase());
          if (fromDir && (fromDir.active !== false || priorIds.includes(fromDir.id))) {
            target = { id: fromDir.id, label: fromDir.label || fromDir.slug || fromDir.id };
          } else {
            // 3. Retired/deleted team fallback: accept an unambiguous recorded label,
            // or ask for the exact team UUID when multiple recorded labels collide.
            const matches = matchRecordedTeamsByLabel(recorded, needle);
            if (matches.length > 1) {
              return { outcome: 'AMBIGUOUS_TEAM', query: needle, matches };
            }
            if (matches.length === 1) {
              target = matches[0];
            }
          }
        }
        if (!target) {
          return { outcome: 'TEAM_NOT_FOUND', slug: needle.toLowerCase() };
        }
        removedLabel = target.label;
        requestPayload = {
          removeTeamIds: [target.id],
          expectedVersion,
          onBehalfOf: personId,
        };
      } else {
        requestPayload = {
          teamIds: [],
          expectedVersion,
          onBehalfOf: personId,
        };
      }

      const updated = await docClient.updateEmailSubmissionSharing(id, requestPayload);
      if (!updated) return { outcome: 'NOT_FOUND' };
      return {
        outcome: 'UNSHARED',
        submission: updated,
        clearedAll: !removedLabel,
        removedLabel,
      };
    } catch (e) {
      if (e instanceof DocBadReference) return { outcome: 'BAD_REFERENCE', detail: e.detail };
      if (e instanceof DocConflict) return { outcome: 'CONFLICT', detail: e.detail };
      if (e instanceof DocForbidden) return { outcome: 'INACTIVE_ACCOUNT' };
      if (e instanceof DirectoryUnavailable) return { outcome: 'DIRECTORY_DOWN' };
      if (e instanceof DocUnavailable) return { outcome: 'DOC_DOWN' };
      throw e;
    }
  }

  async function remove({ submissionId, personId }) {
    const id = validSubmissionId(submissionId);
    if (!id) return { outcome: 'INVALID_ID' };
    try {
      const removed = await docClient.removeEmailSubmission(id, { onBehalfOf: personId });
      if (!removed) return { outcome: 'NOT_FOUND' };
      return { outcome: 'REMOVED', submission: removed };
    } catch (e) {
      if (e instanceof DocUnavailable) return { outcome: 'DOC_DOWN' };
      throw e;
    }
  }

  return { list, status, share, unshare, remove };
}
