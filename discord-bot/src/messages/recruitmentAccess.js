const messages = {
  INVALID: 'Choose a valid website department UUID and the required options.',
  UNLINKED: 'That Discord account has no Misty link.',
  DIRECTORY_DOWN: 'Misty could not look up that member. No change was sent.',
  DIRECTORY_KEY_REFUSED: 'Misty rejected the bot’s directory key. Contact Platform.',
  MISSING_SCOPE: 'The bot lacks the delegated recruitment scope. Contact Platform.',
  ENDPOINT_MISSING: 'The recruitment service is unavailable in this environment. Contact Platform.',
  CONFLICT: 'Someone registered that department at the same time. Check its owner before retrying.',
  UNCONFIRMED: 'Misty could not confirm the change. Check the current assignment before retrying.',
};

export function renderRecruitmentAccess(result, action) {
  const owner = action === 'owner';
  const replies = {
    FORBIDDEN: owner
      ? 'An active Misty superuser must assign the owning team.'
      : 'You need Misty admin access and current membership on the owning team, or superuser access.',
    NOT_FOUND: owner
      ? 'Choose an active Misty team.'
      : 'Check the registered department, its team and the linked member.',
    CHANGED: owner
      ? 'Department owner updated. Existing recruitment grants are unchanged.'
      : action === 'grant'
        ? 'Recruitment access granted for posting and review.'
        : 'Recruitment access revoked for posting and review.',
    UNCHANGED: owner
      ? 'That team already owns the department.'
      : 'The recruitment role was already set that way.',
  };
  return { content: messages[result] ?? replies[result] ?? messages.UNCONFIRMED, ephemeral: true };
}
