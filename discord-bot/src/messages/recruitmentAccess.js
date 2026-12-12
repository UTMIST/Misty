export function renderRecruitmentAccess(result, grant) {
  const replies = {
    CHANGED: grant ? 'Recruitment access granted.' : 'Recruitment access revoked.',
    UNCHANGED: grant
      ? 'The member already has that grant.'
      : 'The member has no current grant for that department.',
    INVALID: 'Enter a linked member and a valid website department ID, such as engineering.',
    NOT_FOUND: 'Eligible member not found.',
    FORBIDDEN: 'Only active Misty superusers can manage recruitment access.',
    UNLINKED: 'That Discord account has no linked Misty member.',
    DIRECTORY_DOWN: 'The directory is temporarily unavailable.',
    UNCONFIRMED: 'Could not confirm the change. Check the current grant before trying again.',
  };
  return { content: replies[result], ephemeral: true };
}
