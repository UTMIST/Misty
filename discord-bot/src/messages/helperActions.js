import { escapeInline as text } from './common.js';

/** Shared recording updates omit requester and voice-channel details. */
export function renderRecordingAnnouncement(subcommand, elapsedMs = 0) {
  switch (subcommand) {
    case 'start':
      return '🔴 Misty started recording this meeting.';
    case 'status':
      return `🔴 Misty is recording this meeting (${Math.round(elapsedMs / 1000)}s elapsed).`;
    case 'stop':
      return '⏳ Misty stopped recording this meeting. Processing — minutes will post here shortly.';
    default:
      return null;
  }
}

/** Render trusted labels and the exact bound arguments for private review. */
export function renderActionSummary({
  commandName,
  subcommand,
  operation,
  options,
  request,
  people,
  team,
  membership: currentMembership,
  promotion,
  website,
  teamSpelling,
}) {
  const member = options.user && people[options.user.personId ?? options.user.id];
  const userLabel = options.user
    ? options.user.personId
      ? `**${text(member.display_name)}**${member.primary_email ? ` (${text(member.primary_email)})` : ''} · person ID: ${text(options.user.personId)}${options.user.id ? ` (<@${options.user.id}>)` : ''}`
      : `${member?.display_name ? `**${text(member.display_name)}** ` : ''}(<@${options.user.id}>)`
    : null;
  const teamSlug = options.team ?? (commandName === 'team' ? options.slug : null);
  const teamLabel = teamSlug
    ? `${team?.label ? `**${text(team.label)}** ` : ''}(${text(teamSlug)})`
    : null;
  const membership = commandName === 'team' && ['add', 'remove', 'update'].includes(subcommand);
  const heading = promotion
    ? `Promote ${userLabel}.\nGlobal access level: ${text(promotion.access_level)} → ${text(options.level)}\nTeam roles and team-admin flags are unchanged.`
    : currentMembership
      ? `Update ${userLabel} on ${teamLabel}.\nTeam role: ${text(currentMembership.role_kind_id)} → ${text(options.role ?? currentMembership.role_kind_id)}\nTeam-admin flag: ${currentMembership.is_team_admin} → ${options.team_admin ?? currentMembership.is_team_admin}\nGlobal access level is unchanged.`
      : membership
        ? `${subcommand === 'remove' ? 'Remove' : 'Add'} ${userLabel} ${subcommand === 'remove' ? 'from' : 'to'} ${teamLabel}.`
        : `**${text(operation.description.replace(/ \(admin\)$/, ''))}**`;
  const args = Object.entries(options).flatMap(([key, value]) => {
    if (membership && ['user', 'team', 'teamId'].includes(key)) return [];
    if (promotion && ['user', 'level'].includes(key)) return [];
    const label = text(key.replaceAll('_', ' '));
    const definition = operation.options.find((option) => option.name === key);
    const rendered =
      definition?.type === 'user'
        ? userLabel
        : key === 'team' || (commandName === 'team' && key === 'slug')
          ? teamLabel
          : text(JSON.stringify(value));
    return [`${label}: ${rendered}`];
  });
  return [
    ...(teamSpelling
      ? [`Did you mean ${teamLabel} for “${text(teamSpelling)}”? Check the team before confirming.`]
      : []),
    heading,
    ...(website?.notes ?? []).map(text),
    ...args,
    request.discordGuildId
      ? `Requested in: <#${request.sourceChannelId ?? request.discordChannelId}> · ${text(request.guildLabel ?? request.discordGuildId)}`
      : 'Requested in this direct message.',
    request.channelUsedParent && ['channel-access', 'helper-limits'].includes(commandName)
      ? `Applies to parent channel: <#${request.discordChannelId}>`
      : null,
    commandName === 'record' && subcommand === 'start'
      ? `Recording location: your voice channel at confirmation. Minutes channel: <#${request.sourceChannelId}>`
      : null,
    commandName === 'record' && subcommand === 'start'
      ? `Save transcript and minutes as a Google Doc: ${(options.save ?? true) ? 'yes' : 'no'}`
      : null,
    commandName === 'record' && subcommand === 'stop'
      ? `Recording voice channel: ${request.recordingVoiceChannelId ? `<#${request.recordingVoiceChannelId}>` : 'no active recording'}. Applies only to the recording active when you asked.`
      : null,
  ]
    .filter(Boolean)
    .join('\n');
}

const searchLabels = {
  team: ['Teams', 'Use the exact team slug for changes.'],
  'cms-access': ['CMS roles you can manage', 'Use the collection label or role ID for changes.'],
  'recruitment-access': [
    'Recruitment departments you can manage',
    'Use the full department UUID when a team owns multiple departments.',
  ],
};

export function renderSearchSummary(commandName, query) {
  return 'Private search · ' + searchLabels[commandName][0] + (query ? ' · ' + text(query) : '');
}

export function renderDirectoryMatches(commandName, matches, { suggested, clarify }) {
  const [title, hint] = searchLabels[commandName];
  const notice = clarify
    ? ['Nothing was changed. Repeat the full request with the exact team slug.']
    : [];
  if (!matches.length)
    return [...notice, '**' + title + '**', 'No matches. Try a shorter search.'].join('\n');
  return [
    ...notice,
    '**' + title + '**',
    ...(suggested ? ['Did you mean one of these?'] : []),
    ...matches.slice(0, 25).map(({ label, id }) => '• ' + text(label) + ' · ' + text(id)),
    ...(matches.length >= 25
      ? ['Showing up to 25 matches. Narrow your search for more specific results.']
      : []),
    hint,
  ].join('\n');
}
