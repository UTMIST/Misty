import { defineCommand } from '../defineCommand.js';
import { myTeamsAutocomplete } from './teamAutocomplete.js';
import {
  renderEmailListResult,
  renderEmailRemoveResult,
  renderEmailSharingResult,
  renderEmailStatusResult,
} from '../messages/emailSubmissions.js';

const ID_OPTION = {
  name: 'id',
  type: 'string',
  required: true,
  maxLength: 64,
  description: 'Email submission UUID (from /email list or receipt email)',
};

const TEAM_OPTION = (name, required, description) => ({
  name,
  type: 'string',
  required,
  maxLength: 80,
  description,
  autocomplete: myTeamsAutocomplete,
});

function collectSlugs(options) {
  return ['team', 'team2', 'team3', 'team4', 'team5']
    .map((key) => options[key])
    .filter((v) => typeof v === 'string' && v.trim());
}

export default defineCommand({
  name: 'email',
  description: 'Inspect, share with teams, unshare, or remove your archived forwarded emails',
  auth: 'linked',
  beta: false,
  ephemeral: true,
  options: [],
  subcommands: [
    {
      name: 'list',
      description: 'List your archived forwarded email submissions and sharing status',
      auth: 'linked',
      ephemeral: true,
      options: [
        {
          name: 'include_removed',
          type: 'boolean',
          required: false,
          description: 'Include removed submissions',
        },
        {
          name: 'page',
          type: 'integer',
          required: false,
          minValue: 1,
          description: 'Page number (10 submissions per page)',
        },
      ],
      async handler({ options, principal, ctx }) {
        const result = await ctx.emailSubmissionService.list({
          personId: principal.person.id,
          includeRemoved: Boolean(options.include_removed),
          page: options.page ?? 1,
        });
        return renderEmailListResult(result);
      },
    },
    {
      name: 'status',
      description: 'Show search status, source link, and confirmed audience for one submission',
      auth: 'linked',
      ephemeral: true,
      options: [ID_OPTION],
      async handler({ options, principal, ctx }) {
        const result = await ctx.emailSubmissionService.status({
          submissionId: options.id,
          personId: principal.person.id,
        });
        return renderEmailStatusResult(result);
      },
    },
    {
      name: 'share',
      description: 'Confirm sharing an archived email with one or more teams',
      auth: 'linked',
      ephemeral: true,
      options: [
        ID_OPTION,
        TEAM_OPTION('team', true, 'Team slug to share with'),
        TEAM_OPTION('team2', false, 'Additional team slug'),
        TEAM_OPTION('team3', false, 'Additional team slug'),
        TEAM_OPTION('team4', false, 'Additional team slug'),
        TEAM_OPTION('team5', false, 'Additional team slug'),
        {
          name: 'replace',
          type: 'boolean',
          required: false,
          description: 'Replace existing shared teams instead of adding to them',
        },
      ],
      async handler({ options, principal, ctx }) {
        const result = await ctx.emailSubmissionService.share({
          submissionId: options.id,
          teamSlugs: collectSlugs(options),
          replace: Boolean(options.replace),
          personId: principal.person.id,
        });
        return renderEmailSharingResult(result);
      },
    },
    {
      name: 'unshare',
      description: 'Revoke team access (omit team to return to private-to-you only)',
      auth: 'linked',
      ephemeral: true,
      options: [
        ID_OPTION,
        TEAM_OPTION(
          'team',
          false,
          'Specific team slug, label, or UUID to revoke (omit to clear all teams)',
        ),
      ],
      async handler({ options, principal, ctx }) {
        const result = await ctx.emailSubmissionService.unshare({
          submissionId: options.id,
          teamSlug: options.team ?? null,
          personId: principal.person.id,
        });
        return renderEmailSharingResult(result);
      },
    },
    {
      name: 'remove',
      description: 'Permanently delete your archived email from Google Drive and Misty search',
      auth: 'linked',
      ephemeral: true,
      options: [ID_OPTION],
      async handler({ options, principal, ctx }) {
        const result = await ctx.emailSubmissionService.remove({
          submissionId: options.id,
          personId: principal.person.id,
        });
        return renderEmailRemoveResult(result);
      },
    },
  ],
  async handler(intent) {
    const sub = this.subcommands.find((s) => s.name === intent.subcommand);
    if (!sub) return { content: 'Something went wrong. Please try again.', ephemeral: true };
    return sub.handler(intent);
  },
});
