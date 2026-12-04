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

function validSubmissionId(value) {
  const trimmed = typeof value === 'string' ? value.trim() : '';
  return UUID_RE.test(trimmed) ? trimmed.toLowerCase() : null;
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

  async function list({ personId, includeRemoved = false }) {
    try {
      const items = await docClient.listEmailSubmissions({ onBehalfOf: personId });
      const visible = includeRemoved
        ? items
        : items.filter((item) => item.search_status !== 'removed' && item.status !== 'removed');
      visible.sort((a, b) =>
        String(b.received_at ?? '').localeCompare(String(a.received_at ?? '')),
      );
      return { outcome: 'LISTED', submissions: visible };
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

      const priorIds = replace
        ? []
        : Array.isArray(existing.audience_team_ids)
          ? existing.audience_team_ids
          : [];
      const mergedIds = [...new Set([...priorIds, ...resolved.teams.map((t) => t.id)])];
      const updated = await docClient.updateEmailSubmissionSharing(id, {
        teamIds: mergedIds,
        onBehalfOf: personId,
      });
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

      let nextIds = [];
      let removedLabel = null;
      if (typeof teamSlug === 'string' && teamSlug.trim()) {
        const resolved = await resolveActiveTeams([teamSlug]);
        if (resolved.notFoundSlug) {
          return { outcome: 'TEAM_NOT_FOUND', slug: resolved.notFoundSlug };
        }
        const targetTeam = resolved.teams[0];
        removedLabel = targetTeam.label;
        const priorIds = Array.isArray(existing.audience_team_ids)
          ? existing.audience_team_ids
          : [];
        nextIds = priorIds.filter((tid) => tid !== targetTeam.id);
      }

      const updated = await docClient.updateEmailSubmissionSharing(id, {
        teamIds: nextIds,
        onBehalfOf: personId,
      });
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
