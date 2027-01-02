import { DIRECTORY_DOWN_MSG, FALLBACK, escapeInline } from './common.js';

const DOC_DOWN_MSG =
  'The documentation service is temporarily unavailable. Please try again shortly.';

function formatAudienceSummary(audience) {
  const teams = Array.isArray(audience?.teams) ? audience.teams : [];
  if (teams.length === 0) {
    return audience?.submitter_active === false ? 'No active member/team access' : 'Private to you';
  }
  const labels = teams.map((t) => `**${escapeInline(t.label || t.team_id)}**`).join(', ');
  return audience?.submitter_active === false ? `Teams: ${labels}` : `You + teams: ${labels}`;
}

function isRemoving(submission) {
  return submission?.persistence_status === 'removing';
}

function isRemoved(submission) {
  return (
    submission?.persistence_status === 'removed' ||
    (submission?.status === 'removed' && !isRemoving(submission))
  );
}

function isAudiencePending(submission) {
  if (isRemoved(submission) || isRemoving(submission)) return false;
  return submission?.sharing_sync_pending === true || submission?.confirmed_audience == null;
}

function formatAudience(submission) {
  if (isRemoved(submission)) return 'Removed (no access)';
  if (isRemoving(submission)) return 'Deletion in progress (Drive revocation unconfirmed)';
  if (isAudiencePending(submission)) {
    const requested = submission?.requested_audience ?? {
      submitter_active: submission?.submitter_share_active !== false,
      teams: (Array.isArray(submission?.audience_team_ids) ? submission.audience_team_ids : []).map(
        (tid, idx) => ({
          team_id: tid,
          label: submission?.audience_team_labels?.[idx] || tid,
        }),
      ),
    };
    return `Pending Drive confirmation (requested: ${formatAudienceSummary(requested)})`;
  }
  return formatAudienceSummary(submission.confirmed_audience);
}

function formatSearchState(submission) {
  const state = submission?.search_status || 'received';
  switch (state) {
    case 'indexed':
      return 'indexed (searchable)';
    case 'delayed':
      return 'delayed (retrying automatically)';
    case 'received':
      return 'received (archiving)';
    case 'failed':
      return `failed${submission?.last_error ? ` (${escapeInline(submission.last_error)})` : ''}`;
    case 'removed':
      return submission?.persistence_status === 'removing'
        ? 'removed from search (Google Drive deletion still in progress)'
        : 'removed';
    default:
      return escapeInline(state);
  }
}

function formatDate(iso) {
  if (typeof iso !== 'string' || !iso) return 'unknown date';
  return iso.slice(0, 10);
}

function renderOneLine(sub) {
  const subj = escapeInline((sub.subject || '(No subject)').slice(0, 90));
  const date = formatDate(sub.received_at);
  const state = formatSearchState(sub);
  const audience = formatAudience(sub);
  const link = sub.doc_url ? ` · <${sub.doc_url}>` : '';
  return `• **${subj}** (${date}) — ${state} · ${audience} · id: \`${sub.submission_id}\`${link}`;
}

/** Render `/email list`. */
export function renderEmailListResult(result) {
  const content = (() => {
    switch (result.outcome) {
      case 'LISTED': {
        const total = Number.isInteger(result.total) ? result.total : result.submissions.length;
        if (total === 0 || result.submissions.length === 0) {
          return 'You have no archived forwarded emails. Forward a message from a verified email address to archive it privately.';
        }
        const page = Number.isInteger(result.page) ? result.page : 1;
        const totalPages = Number.isInteger(result.totalPages)
          ? result.totalPages
          : Math.max(1, Math.ceil(total / 10));
        const lines = result.submissions.map(renderOneLine);
        if (totalPages > 1) {
          const nextHint =
            page < totalPages
              ? ` — run \`/email list page:${page + 1}\` for older submissions`
              : '';
          lines.push(`_(Page ${page} of ${totalPages} · ${total} total${nextHint}.)_`);
        }
        return lines.join('\n');
      }
      case 'DOC_DOWN':
        return DOC_DOWN_MSG;
      default:
        return FALLBACK;
    }
  })();
  return { content, ephemeral: true };
}

/** Render `/email status`. */
export function renderEmailStatusResult(result) {
  const content = (() => {
    switch (result.outcome) {
      case 'FOUND': {
        const s = result.submission;
        const subj = escapeInline(s.subject || '(No subject)');
        const removed = isRemoved(s);
        const removing = isRemoving(s);
        const pendingAudience = isAudiencePending(s);
        const lines = [
          `**${subj}**`,
          `Submission ID: \`${s.submission_id}\``,
          `Received (UTC): ${escapeInline(s.received_at || 'unknown')}`,
          `Search status: **${formatSearchState(s)}**`,
          removed || removing || pendingAudience
            ? `Audience: ${formatAudience(s)}`
            : `Confirmed audience: ${formatAudience(s)}`,
        ];
        if (pendingAudience) {
          lines.push(
            '⚠️ Google Drive permissions have not yet been confirmed for the latest sharing change; reconciliation will retry automatically.',
          );
        }
        if (s.doc_url) lines.push(`Source Google Doc: <${s.doc_url}>`);
        if (s.persistence_status === 'removing') {
          lines.push(
            '⚠️ Google Drive deletion and access revocation are still in progress (not yet confirmed).',
          );
        }
        if (s.omitted_attachment_count > 0) {
          lines.push(`⚠️ ${s.omitted_attachment_count} attachment(s) omitted (message text only).`);
        }
        if (s.truncated) {
          lines.push('⚠️ Message text was truncated to the size limit.');
        }
        return lines.join('\n');
      }
      case 'INVALID_ID':
        return 'Please provide a valid submission UUID (see `/email list`).';
      case 'NOT_FOUND':
        return 'No forwarded email submission with that ID was found on your account.';
      case 'DOC_DOWN':
        return DOC_DOWN_MSG;
      default:
        return FALLBACK;
    }
  })();
  return { content, ephemeral: true };
}

/** Render `/email share` and `/email unshare`. */
export function renderEmailSharingResult(result) {
  const content = (() => {
    switch (result.outcome) {
      case 'SHARED': {
        const s = result.submission;
        const lines = [
          `✅ Updated sharing for **${escapeInline(s.subject || s.submission_id)}**.`,
          `Confirmed audience: ${formatAudience(s)}`,
          `Search status: **${formatSearchState(s)}**`,
        ];
        if (s.doc_url) lines.push(`Source Google Doc: <${s.doc_url}>`);
        return lines.join('\n');
      }
      case 'UNSHARED': {
        const s = result.submission;
        const detail = result.clearedAll
          ? 'Revoked all team sharing.'
          : `Revoked sharing for **${escapeInline(result.removedLabel)}**.`;
        return [
          `✅ ${detail}`,
          `Confirmed audience: ${formatAudience(s)}`,
          ...(s.doc_url ? [`Source Google Doc: <${s.doc_url}>`] : []),
        ].join('\n');
      }
      case 'EMPTY_TEAMS':
        return 'Select at least one team to share with.';
      case 'INVALID_ID':
        return 'Please provide a valid submission UUID (see `/email list`).';
      case 'NOT_FOUND':
        return 'No forwarded email submission with that ID was found on your account.';
      case 'TEAM_NOT_FOUND':
        return `There's no active team with slug \`${escapeInline(result.slug)}\`.`;
      case 'AMBIGUOUS_TEAM': {
        const choices = (result.matches ?? [])
          .map((m) => `**${escapeInline(m.label)}** (\`${m.id}\`)`)
          .join(', ');
        return `Multiple shared teams match \`${escapeInline(result.query)}\`: ${choices}. Re-run \`/email unshare\` with the exact team UUID.`;
      }
      case 'CONFLICT':
        if (typeof result.detail === 'string' && result.detail.includes('synced Google Group')) {
          return `Cannot share with that team yet: ${escapeInline(result.detail)}. Ask an admin to run \`/team google-sync\` first so channel retrieval stays authorized.`;
        }
        if (typeof result.detail === 'string' && result.detail.includes('modified concurrently')) {
          return 'That submission was updated by another request. Run `/email status` and try again.';
        }
        return `Could not update sharing right now: ${escapeInline(result.detail || 'conflict')}.`;
      case 'BAD_REFERENCE':
        return `Invalid team selection: ${escapeInline(result.detail)}.`;
      case 'INACTIVE_ACCOUNT':
        return 'Your directory account is no longer active.';
      case 'DIRECTORY_DOWN':
        return DIRECTORY_DOWN_MSG;
      case 'DOC_DOWN':
        return DOC_DOWN_MSG;
      default:
        return FALLBACK;
    }
  })();
  return { content, ephemeral: true };
}

/** Render `/email remove`. */
export function renderEmailRemoveResult(result) {
  const content = (() => {
    switch (result.outcome) {
      case 'REMOVED': {
        const s = result.submission;
        const pending = s.persistence_status === 'removing';
        return pending
          ? `✅ Removed submission \`${s.submission_id}\` from Misty's catalog and search immediately. ⚠️ Google Drive deletion and access revocation are still in progress and not yet confirmed — check \`/email status\` shortly.`
          : `✅ Permanently removed submission \`${s.submission_id}\` from Google Drive and Misty's search catalog.`;
      }
      case 'INVALID_ID':
        return 'Please provide a valid submission UUID (see `/email list`).';
      case 'NOT_FOUND':
        return 'No forwarded email submission with that ID was found on your account.';
      case 'DOC_DOWN':
        return DOC_DOWN_MSG;
      default:
        return FALLBACK;
    }
  })();
  return { content, ephemeral: true };
}
