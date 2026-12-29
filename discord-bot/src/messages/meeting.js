export const pdfDeliveryNotices = {
  unavailable: 'Recording stopped. The minutes PDF could not be generated.',
  failed: 'Recording stopped. The minutes PDF could not be posted.',
  uncertain:
    'Recording stopped. Delivery of the minutes PDF is unconfirmed. Check the original recording text channel for the attachment.',
};

export function unconfirmedStopNotice(sessionId) {
  return `Recording ended. Recovery of the minutes is unconfirmed. Check the original recording channel or contact a Misty admin.${sessionId ? ` Meeting ID: ${sessionId}.` : ''}`;
}

function safeTitle(title) {
  return (title || 'Meeting')
    .replace(/[\r\n]+/g, ' ')
    .replace(/([\\`*_{}[\]()#+.!|>~<>])/g, '\\$1')
    .slice(0, 400);
}

export function recordingSupportNote(supportRef) {
  return supportRef ? `\nSupport reference \`${supportRef}\`` : '';
}

/** A pointer only: never copy summary, decisions, participants or transcript. */
export function meetingLinkMessage(record, { editing = false, supportRef } = {}) {
  const requester = record.requester_discord_id;
  const time = Date.parse(record.started_at);
  const started = Number.isFinite(time) ? ` · <t:${Math.floor(time / 1000)}:f>` : '';
  const adminOnly = !record.audience_team_ids?.length;
  return {
    content:
      `${requester ? `<@${requester}> ` : ''}📄 **${safeTitle(record.title)}**${started}\n` +
      `Saved Google Doc with minutes and the full transcript: <${record.doc_url}>\n` +
      (adminOnly ? 'This record is admin-only. ' : '') +
      'You need your own Drive access; this link does not grant access.' +
      recordingSupportNote(supportRef) +
      // Recovery identifies the original post by this exact suffix.
      `\nMeeting ID: \`${record.meeting_id}\``,
    allowedMentions: { parse: [], users: requester && !editing ? [requester] : [] },
  };
}

/** Describe persistence and delivery separately, without claiming a partial save succeeded. */
export function meetingRecordNotice(record, meetingId, delivery, hasPdf = true) {
  const reference = ` Meeting ID: ${meetingId}.`;
  const keepPdf = hasPdf ? ' If the PDF arrived, keep it.' : '';
  const status = delivery?.persistenceStatus ?? record?.status;
  if (['posted', 'receipt_pending', 'refresh_pending'].includes(delivery?.status)) return null;
  if (delivery?.status === 'disabled' || ['removing', 'removed', 'inaccessible'].includes(status)) {
    return `⚠️ The Google Doc record is unavailable.${keepPdf} Contact a Misty admin.` + reference;
  }
  if (status === 'saved' && delivery?.status === 'failed') {
    return (
      '⚠️ The Google Doc is saved, but its link could not be delivered. Misty will retry delivery automatically from the saved meeting reference.' +
      reference
    );
  }
  if (status === 'saved') {
    return 'The Google Doc is saved. Delivery of its link is unconfirmed.' + reference;
  }
  if (status === 'failed') {
    return (
      `⚠️ The Google Doc save failed.${keepPdf} Contact a Misty admin for recovery.` + reference
    );
  }
  if (status === 'handoff_pending') {
    return (
      `⚠️ The Google Doc save is delayed. Misty will retry the hand-off for up to 30 minutes.${keepPdf} Contact a Misty admin if it remains unavailable.` +
      reference
    );
  }
  if (!['pending', 'creating', 'doc_created', 'shared', 'create_uncertain'].includes(status)) {
    return (
      `The Google Doc save is unconfirmed.${keepPdf} Contact a Misty admin for recovery.` +
      reference
    );
  }
  return (
    `The Google Doc save is still processing. Its link will post here after saving succeeds.${keepPdf}` +
    reference
  );
}
