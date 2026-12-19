import { withSpan } from './telemetry.js';
import { resolvePrincipal } from './auth/principal.js';
import { authorize } from './auth/policy.js';
import { DirectoryUnavailable } from './clients/directoryClient.js';
import { authMessages } from './messages/auth.js';
import { checkOnce } from './helperChecks.js';

/**
 * Select the commands available in the Discord guild where an intent originated.
 *
 * @param {Map<string, object>} commands Full application command registry.
 * @param {object} intent Surface-neutral invocation intent.
 * @param {object} appContext Application services and deployment metadata.
 * @returns {Map<string, object>} Registry available to the current invocation.
 */
function commandsAvailableToIntent(commands, intent, appContext) {
  const includeBeta = Boolean(
    appContext.discordGuildId && intent.discordGuildId === appContext.discordGuildId,
  );
  return new Map([...commands].filter(([, candidate]) => !candidate.beta || includeBeta));
}

// The single Policy Enforcement Point: authenticate -> authorize -> dispatch.
// Command handlers never re-implement any of this.
//
/**
 * Authenticate and authorize a surface-neutral command intent.
 *
 * @param {object} intent Command invocation metadata.
 * @param {object} dependencies Command registry and shared application context.
 * @returns {Promise<object>} Authorized command/principal, or an error reply.
 */
export async function authorizeCommand(intent, { commands, appContext, checks = new Map() }) {
  const command = commands.get(intent.commandName);
  if (!command || !commandsAvailableToIntent(commands, intent, appContext).has(command.name)) {
    return { error: authMessages.denied('forbidden') };
  }

  const activeSubcommand = intent.subcommand
    ? command.subcommands.find((s) => s.name === intent.subcommand)
    : null;
  if (intent.subcommand && !activeSubcommand) return { error: authMessages.denied('forbidden') };
  const rawAuth = activeSubcommand?.auth ?? command.auth;
  const resolvedAuth = typeof rawAuth === 'function' ? rawAuth(intent) : rawAuth;
  const policy = resolvedAuth ?? 'linked'; // fail-secure default

  // --- Authentication ---
  let principal = null;
  if (intent.requireLinked || policy !== 'public' || command.identifyCaller) {
    try {
      principal = await checkOnce(checks, `principal:${intent.discordUserId}`, () =>
        resolvePrincipal(appContext.directory, intent.discordUserId),
      );
    } catch (e) {
      if (e instanceof DirectoryUnavailable) {
        // Optional identification must not turn a public command into an
        // unavailable one. It simply falls back to anonymous visibility.
        if (policy === 'public' && !intent.requireLinked) principal = null;
        else return { error: authMessages.unavailable() }; // fail closed
      } else {
        throw e;
      }
    }
  }

  // Helper tools always require the requesting user's current, active identity,
  // including tools backed by public slash commands. Never accept model identity.
  if (
    intent.requireLinked &&
    (!principal ||
      principal.person.active === false ||
      (intent.expectedPersonId && principal.person.id !== intent.expectedPersonId) ||
      (intent.expiresAt && Date.now() >= intent.expiresAt))
  ) {
    return { error: authMessages.denied('not_linked') };
  }

  // --- Authorization ---
  const decision = authorize(policy, principal);
  if (!decision.ok) return { error: authMessages.denied(decision.reason) };
  return { command, principal };
}

/** Dispatch through the shared policy check; unknown commands return null. */
export function dispatch(intent, deps) {
  return withSpan('command', (span) => execute(intent, deps, span));
}

async function execute(intent, { commands, appContext, checks = new Map() }, span) {
  if (!commands.has(intent.commandName)) {
    span.outcome('denied');
    return null;
  }
  const { command, principal, error } = await authorizeCommand(intent, {
    commands,
    appContext,
    checks,
  });
  if (error) {
    span.outcome('denied');
    if (intent.requireLinked) throw new Error('Helper command is no longer authorized');
    return error;
  }

  // --- Dispatch ---
  try {
    const availableCommands = commandsAvailableToIntent(commands, intent, appContext);
    return await command.handler({
      options: intent.options ?? {},
      subcommand: intent.subcommand ?? null,
      principal,
      ctx: {
        ...appContext,
        commands: availableCommands,
        sharedHelp: intent.sharedHelp === true,
        propagateWriteErrors: intent.requireLinked === true,
      },
      discordUserId: intent.discordUserId,
      discordHandle: intent.discordHandle,
      discordGuildId: intent.discordGuildId ?? null,
      discordChannelId: intent.discordChannelId ?? null,
      channelUsedParent: Boolean(intent.channelUsedParent),
    });
  } catch (err) {
    span.outcome('failed');
    if (intent.requireLinked) {
      console.error(`Helper command ${intent.commandName} failed`);
      // Let the pending action stop the batch; do not turn an unexpected
      // execution failure into an ordinary result or expose backend details.
      throw new Error('Helper command failed');
    }
    console.error(`Command ${intent.commandName} failed:`, err);
    return authMessages.internalError();
  }
}

// Autocomplete cannot be deferred and has a hard ~3s Discord budget, so the
// principal lookup must not be allowed to consume it. Resolve with `null` after
// this many ms; protected autocomplete returns no suggestions, while public
// autocomplete can run with an anonymous principal. Any directory call left in
// flight resolves harmlessly.
// NOTE: this timeout runs sequentially before command-specific autocomplete
// budgets (e.g. doc.js's AUTOCOMPLETE_TIMEOUT_MS). Their sum must stay under
// Discord's ~3s autocomplete window (doc-command.test.js enforces sum <= 2800).
// Raised 1000 -> 2000 to absorb Neon compute cold-start (~1.0-1.4s on an idle
// branch), which was pushing the principal lookup past 1000ms and resolving it
// to an anonymous principal (empty /team suggestions). Stopgap: the durable fix
// is keeping the directory DB warm (Neon autosuspend) or caching the lookup.
export const PRINCIPAL_AUTOCOMPLETE_TIMEOUT_MS = 2000;

// Resolve to `null` on timeout or rejection — never rejects.
function resolveWithTimeout(promise, ms) {
  return new Promise((resolve) => {
    const timer = setTimeout(() => resolve(null), ms);
    timer.unref?.();
    promise.then(
      (value) => {
        clearTimeout(timer);
        resolve(value);
      },
      () => {
        clearTimeout(timer);
        resolve(null);
      },
    );
  });
}

// Surface-agnostic autocomplete dispatch. Sibling to `dispatch`: takes a neutral
// autocomplete intent, resolves the focused option's resolver, and returns up to
// 25 { name, value } suggestions. BEST-EFFORT — it never throws to the surface.
// Any failure (unlinked caller, directory down, cold DB, resolver error) yields
// []. Autocomplete cannot be deferred, so a slow/failed lookup simply produces no
// suggestions and the user types the value manually.
export async function dispatchAutocomplete(intent, { commands, appContext }) {
  const command = commands.get(intent.commandName);
  if (!command) return [];
  const activeOptions = intent.subcommand
    ? (command.subcommands.find((s) => s.name === intent.subcommand)?.options ?? [])
    : command.options;
  const option = activeOptions.find((o) => o.name === intent.focusedOption);
  if (!option || typeof option.autocomplete !== 'function') return [];

  let policy;
  try {
    const activeSubcommand = intent.subcommand
      ? command.subcommands.find((s) => s.name === intent.subcommand)
      : null;
    const rawAuth = activeSubcommand?.auth ?? command.auth;
    const resolvedAuth = typeof rawAuth === 'function' ? rawAuth(intent) : rawAuth;
    policy = resolvedAuth ?? 'linked';
  } catch {
    return [];
  }

  const principal = await resolveWithTimeout(
    resolvePrincipal(appContext.directory, intent.discordUserId),
    PRINCIPAL_AUTOCOMPLETE_TIMEOUT_MS,
  );
  if (!authorize(policy, principal).ok) return [];

  try {
    const suggestions = await option.autocomplete({
      typed: intent.typed ?? '',
      options: intent.options ?? {},
      principal,
      ctx: appContext,
    });
    return Array.isArray(suggestions) ? suggestions.slice(0, 25) : [];
  } catch {
    return [];
  }
}
