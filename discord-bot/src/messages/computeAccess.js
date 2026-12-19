import { escapeInline } from './common.js';

const messages = {
  INVALID: 'Choose either a Discord member or a Misty person ID. A ban also needs a reason.',
  UNLINKED: 'That Discord account has no Misty link. Use the Misty person ID instead.',
  DIRECTORY_DOWN: 'Misty could not look up that member. No change was sent.',
  DIRECTORY_KEY_REFUSED: 'Misty rejected the bot’s directory key. Contact Platform.',
  MISSING_SCOPE: 'The bot lacks the delegated compute scope. Contact Platform.',
  ENDPOINT_MISSING: 'Compute bans are unavailable in this environment. Contact Platform.',
  FORBIDDEN:
    'Misty admins can ban or unban members. Acting on an admin or superuser takes a superuser.',
  NOT_FOUND: 'No Misty member has that ID.',
  UNCONFIRMED:
    'Misty could not confirm the change. Check the member’s compute status before retrying.',
};

export function renderComputeAccess(result, action) {
  const replies = {
    CHANGED:
      action === 'ban'
        ? 'Compute ban recorded. The compute host removes access at its next sync, usually within five minutes.'
        : 'Compute ban lifted. The compute host restores the account at its next sync. The member then registers an SSH key again.',
    UNCHANGED: 'That member has no compute ban in force.',
  };
  return { content: messages[result] ?? replies[result] ?? messages.UNCONFIRMED, ephemeral: true };
}

export function renderComputeStatus({ active, banned, reason, expires_at: expiresAt }) {
  const lines = [];
  if (!active) lines.push('This Misty account is inactive, so it has no compute access.');
  if (banned) {
    const until = expiresAt
      ? `until ${new Date(expiresAt).toISOString().slice(0, 16).replace('T', ' ')} UTC`
      : 'until lifted';
    lines.push(`Banned from compute ${until}. Reason: ${escapeInline(reason ?? '').slice(0, 400)}`);
  } else if (active) lines.push('Not banned from compute.');
  else lines.push('No compute ban is in force.');
  return { content: lines.join('\n'), ephemeral: true, allowedMentions: { parse: [] } };
}
