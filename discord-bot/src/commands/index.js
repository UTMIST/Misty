import github from './github.js';
import link from './link.js';
import verifyCode from './verify-code.js';
import addEmail from './add-email.js';
import verifyEmail from './verify-email.js';
import whoami from './whoami.js';
import seed from './seed.js';
import promote from './promote.js';
import team from './team.js';
import myTeams from './my-teams.js';
import doc from './doc.js';
import channelAccess from './channel-access.js';
import recruitmentAssignTeam from './recruitment-assign-team.js';
import recruitmentAccess from './recruitment-access.js';
import cmsAccess from './cms-access.js';
import cmsAssignTeam from './cms-assign-team.js';
import computeAccess from './compute-access.js';
import help from './help.js';
import record from './record.js';
import qna from './qna.js';
import helperLimits from './helper-limits.js';
import bug from './bug.js';

// Single source of truth for the command set: consumed by the router (dispatch)
// and by registerCommands.js (Discord registration). Add a command = one import
// + one entry here.
export const commands = new Map([
  [link.name, link],
  [github.name, github],
  [verifyCode.name, verifyCode],
  [addEmail.name, addEmail],
  [verifyEmail.name, verifyEmail],
  [whoami.name, whoami],
  [seed.name, seed],
  [promote.name, promote],
  [team.name, team],
  [myTeams.name, myTeams],
  [doc.name, doc],
  [channelAccess.name, channelAccess],
  [recruitmentAssignTeam.name, recruitmentAssignTeam],
  [recruitmentAccess.name, recruitmentAccess],
  [cmsAccess.name, cmsAccess],
  [cmsAssignTeam.name, cmsAssignTeam],
  [computeAccess.name, computeAccess],
  [help.name, help],
  [record.name, record],
  [qna.name, qna],
  [bug.name, bug],
  [helperLimits.name, helperLimits],
]);

// Split a command list into release channels for registration:
// - stable commands register globally (every production server)
// - beta commands (`beta: true`) register ONLY to the dedicated
//   testing guild, so they stay exclusive to that server and never reach prod.
export function partitionCommands(list) {
  return {
    stable: list.filter((c) => !c.beta),
    beta: list.filter((c) => c.beta),
  };
}
