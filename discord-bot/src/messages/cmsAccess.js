export function renderCmsAccess(result, grant) {
  const messages = {
    CHANGED: grant ? 'CMS role granted.' : 'CMS role revoked.',
    UNCHANGED: grant
      ? 'This member already has that CMS role.'
      : 'This member has no active grant for that CMS role.',
    UNLINKED: 'That Discord account has no Misty link.',
    FORBIDDEN:
      'Misty refused the change. Active Misty superusers and active admins who belong to the owning team can manage this CMS role.',
    MISSING_SCOPE:
      'The Misty bot needs the `cms:write` directory permission. Contact a Misty operator.',
    DIRECTORY_KEY_REFUSED:
      'The Misty directory rejected the bot credential. Contact a Misty operator.',
    NOT_FOUND: 'The CMS role or eligible member could not be found.',
    INVALID: 'Choose a member and enter a valid CMS role ID, such as `engineering-page`.',
    DIRECTORY_DOWN: 'The Misty directory is temporarily unavailable.',
    UNCONFIRMED:
      'Misty could not confirm the CMS access change. Check the member’s current access before retrying.',
  };
  return { content: messages[result], ephemeral: true };
}

export function renderCmsOwnerChange(result, collection, team) {
  const messages = {
    CHANGED: `**${collection}** is now owned by **${team}**. Existing CMS grants were retained.`,
    UNCHANGED: `**${team}** already owns **${collection}**.`,
    FORBIDDEN: 'Only active Misty superusers can assign CMS collection owners.',
    MISSING_SCOPE:
      'The Misty bot needs the `cms:configure:delegated` directory permission. Contact a Misty operator.',
    DIRECTORY_KEY_REFUSED:
      'The Misty directory rejected the bot credential. Contact a Misty operator.',
    NOT_FOUND: 'Choose an active Misty team.',
    CONFLICT: 'This CMS role was just registered. Run the command again to assign its owner.',
    INVALID: 'Choose a CMS collection and an active Misty team.',
    UNCONFIRMED:
      'Misty could not confirm the ownership change. Check the current owner before retrying.',
  };
  return { content: messages[result], ephemeral: true };
}
