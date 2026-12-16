import { DirectoryUnavailable } from '../clients/directoryClient.js';
import { defineCommand } from '../defineCommand.js';
import { renderRecruitmentAccess } from '../messages/recruitmentAccess.js';
import { validDepartment } from './recruitment-access.js';
import { allTeamsAutocomplete } from './teamAutocomplete.js';

export default defineCommand({
  name: 'recruitment-assign-team',
  description:
    'Register or transfer a hiring department to a Misty team, keeping existing recruitment grants',
  auth: 'superuser',
  options: [
    {
      name: 'department',
      type: 'string',
      required: true,
      description: 'Hiring department UUID from this environment’s website',
    },
    {
      name: 'team',
      type: 'string',
      required: true,
      description: 'Owning Misty team',
      autocomplete: allTeamsAutocomplete,
    },
  ],
  async handler({ options, principal, ctx }) {
    if (
      !validDepartment(options.department) ||
      typeof options.team !== 'string' ||
      !/^[a-z0-9_.]+$/.test(options.team)
    )
      return renderRecruitmentAccess('INVALID');
    try {
      const result = await ctx.directory.assignRecruitmentOwner({
        requesterId: principal.person.id,
        departmentId: options.department,
        teamSlug: options.team,
      });
      return renderRecruitmentAccess(result, 'owner');
    } catch (error) {
      if (error instanceof DirectoryUnavailable) return renderRecruitmentAccess('UNCONFIRMED');
      throw error;
    }
  },
});
