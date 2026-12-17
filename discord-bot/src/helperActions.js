import { randomBytes } from 'node:crypto';
import { failureOutcome } from './telemetry.js';
import { checkOnce } from './helperChecks.js';

const ACTION_TTL_MS = 120000;
export const MAX_HELPER_ACTIONS = 25;
export class PendingActionsFull extends Error {}
export class RecruitmentOwnershipConflict extends Error {}
export class ActionBudgetExceeded extends Error {
  constructor() {
    super(
      'I could not start the full request. Nothing was changed. Ask for document research and the changes in separate requests.',
    );
  }
}

/** One review and single-use claim for every command proposed in a tool batch. */
export function combineHelperActions(actions) {
  actions = actions.flatMap((action) => action.actions ?? [action]);
  if (actions.length > MAX_HELPER_ACTIONS) throw new Error('Too many proposed actions.');
  if (actions.some((action) => action.userId !== actions[0].userId)) {
    throw new Error('Actions must belong to the same requester.');
  }
  // Unresolved team names produce a private clarification, never a partial batch.
  const clarification = actions.find((action) => action.clarifyTeam);
  if (clarification) return clarification;
  // A transfer can change the owner pinned by a grant preview or make
  // another department's previously unique team slug ambiguous.
  const recruitment = actions.map((a) => a.websiteTarget).filter((t) => t?.departmentId);
  const transfers = recruitment.filter((target) => target.assignedTeam);
  function checkTransfers() {
    if (!transfers.length) return;
    for (const grant of recruitment) {
      if (grant.assignedTeam) continue;
      if (
        transfers.some(
          (t) => t.departmentId === grant.departmentId || t.assignedTeam === grant.lookupTeam,
        ) ||
        grant.fillsLookup(transfers)
      )
        throw new RecruitmentOwnershipConflict('Separate department transfers from grant changes.');
    }
  }
  checkTransfers();
  const targets = actions.flatMap((action) => [
    ...(action.membershipTarget
      ? [JSON.stringify([action.membershipTarget.personId, action.membershipTarget.teamId])]
      : []),
    ...(action.websiteTarget ? [action.websiteTarget.key] : []),
    ...(action.promotionTarget ? [JSON.stringify(['promote', action.promotionTarget])] : []),
  ]);
  if (new Set(targets).size !== targets.length)
    throw new Error('Duplicate member targets. Nothing was changed.');
  if (actions.length === 1) return actions[0];
  const batch = {
    actions,
    userId: actions[0].userId,
    confirm: actions.some((action) => action.confirm),
    publicRead: actions.every((action) => action.publicRead && !action.confirm),
    summary: actions.map((action, i) => `${i + 1}. ${action.summary}`).join('\n\n'),
    async check(checks = new Map()) {
      for (const action of actions) await checkOnce(checks, action, () => action.check(checks));
      checkTransfers();
    },
    setExpiresAt(expiresAt) {
      for (const action of actions) action.setExpiresAt?.(expiresAt);
    },
    async execute(checks = new Map()) {
      // Preflight the entire proposal before any command can change state.
      await batch.check(checks);
      const replies = [];
      for (const [index, action] of actions.entries()) {
        try {
          const beforeEffect = new Map();
          await action.check(beforeEffect);
          replies.push({ ...(await action.execute(beforeEffect)), check: action.check });
        } catch (error) {
          replies.push({
            // This content-free failure receipt is safe even when authorization
            // was lost. Successful payloads keep their own delivery checks.
            safeFailure: true,
            failureResult: failureOutcome(error),
            content: `Action ${index + 1} could not be completed. Earlier actions may have completed; remaining actions were not run. Check the current state before asking again.`,
          });
          break;
        }
      }
      return { replies };
    },
  };
  return batch;
}

/** Short-lived, user-bound actions. Claim synchronously before any awaited work. */
export function createHelperActions() {
  const pending = new Map();
  function prune(now = Date.now()) {
    for (const [id, entry] of pending) if (entry.expires <= now) pending.delete(id);
  }
  return {
    add(action, onClaim) {
      prune();
      if (
        pending.size >= 500 ||
        [...pending.values()].filter((e) => e.action.userId === action.userId).length >= 8
      ) {
        throw new PendingActionsFull('Too many pending actions. Cancel one or wait two minutes.');
      }
      const token = randomBytes(18).toString('base64url');
      const expires = Date.now() + ACTION_TTL_MS;
      action.setExpiresAt?.(expires);
      pending.set(token, { action, expires, presented: false, onClaim });
      return token;
    },
    // Reserve before I/O, then start the user's window once the UI is delivered.
    // Reviewing the same token again must never keep it alive indefinitely.
    presented(token, userId) {
      const now = Date.now();
      prune(now);
      const entry = pending.get(token);
      if (!entry || entry.action.userId !== userId) return false;
      if (entry.presented) return true;
      entry.presented = true;
      entry.expires = now + ACTION_TTL_MS;
      entry.action.setExpiresAt?.(entry.expires);
      return true;
    },
    get(token, userId) {
      prune();
      const entry = pending.get(token);
      return entry?.action.userId === userId ? entry.action : null;
    },
    take(token, userId) {
      const action = this.get(token, userId);
      if (action) {
        const { onClaim } = pending.get(token);
        pending.delete(token);
        onClaim?.();
      }
      return action;
    },
  };
}
