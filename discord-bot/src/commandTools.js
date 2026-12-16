import { createDirectorySearch, queryOption, suggestMembershipTeam } from './directorySearch.js';
import { commands } from './commands/index.js';
import { createWebsiteAccessTools, prepareWebsiteAccess } from './websiteAccessTools.js';
import { authorizeCommand, dispatch } from './router.js';
import { renderActionSummary } from './messages/helperActions.js';
import { checkOnce } from './helperChecks.js';
import { combineHelperActions, MAX_HELPER_ACTIONS } from './helperActions.js';
import {
  resolvePersonTarget,
  validatePersonReference,
  PersonResolutionError,
} from './services/personResolver.js';

import { MembershipStateChanged } from './services/teamService.js';
import { PromotionRejected } from './services/promotionService.js';

export const llmSafe = true;

// Deliberate allowlist. Adding a slash command never automatically gives the
// model a new capability. Identity/email verification stays outside this list.
const OPERATIONS = [
  ['team', 'list'],
  ['team', 'roster'],
  ['my-teams'],
  ['whoami'],
  ['help'],
  ['bug'],
  ['doc', 'list'],
  ['doc', 'add', true],
  ['doc', 'remove', true],
  ['team', 'create', true],
  ['team', 'rename', true],
  ['team', 'add', true],
  ['team', 'remove', true],
  ['team', 'update', true],
  ['seed', null, true],
  ['promote', null, true],
  ['team', 'google-status'],
  ['team', 'google-sync', true],
  ['channel-access', 'show'],
  ['channel-access', 'set', true],
  ['channel-access', 'append', true],
  ['channel-access', 'clear', true],
  ['helper-limits', 'show'],
  ['helper-limits', 'set', true],
  ['record', 'status'],
  ['record', 'start', true],
  ['record', 'stop', true],
  ['qna'],
];

// Reply visibility is independent of slash-command authentication/ephemerality.
const PUBLIC_READS = new Set(['team_list', 'team_roster', 'help', 'bug']);

function optionSchema(option) {
  if (option.type === 'boolean') return { type: 'boolean', description: option.description };
  return {
    type: 'string',
    description:
      option.type === 'user'
        ? 'Discord user ID from an explicit user mention. Ask for a mention if unknown.'
        : option.description,
    minLength: 1,
    maxLength: option.maxLength ?? 1000,
    ...(option.type === 'user' && { pattern: '^[0-9]{1,20}$' }),
    ...(option.choices && { enum: option.choices.map((choice) => choice.value) }),
  };
}

const personReferenceSchema = {
  anyOf: [
    { type: 'string', pattern: '^[0-9]{1,20}$', minLength: 1, maxLength: 20 },
    {
      type: 'object',
      additionalProperties: false,
      properties: {
        name: { type: 'string', minLength: 1, maxLength: 200 },
        email: { type: 'string', minLength: 1, maxLength: 320 },
      },
      anyOf: [{ required: ['name'] }, { required: ['email'] }],
    },
  ],
  description:
    'An explicit Discord mention ID, or {name, email} with either or both filters. Never invent an ID. Use both name and email to clarify an ambiguous name.',
};

function validatedOptions(input, options, personTargets = false) {
  if (
    !input ||
    typeof input !== 'object' ||
    Array.isArray(input) ||
    JSON.stringify(input).length > 4000
  ) {
    throw new Error('Invalid tool arguments.');
  }
  if (Object.keys(input).some((key) => !options.some((o) => o.name === key))) {
    throw new Error('Unexpected tool argument.');
  }
  const result = {};
  for (const option of options) {
    const value = input[option.name];
    if (value === undefined) {
      if (option.required) throw new Error(`Missing ${option.name}.`);
      continue;
    }
    if (personTargets && option.name === 'user') {
      result.user = validatePersonReference(value);
      continue;
    }
    const schema = optionSchema(option);
    if (
      typeof value !== schema.type ||
      (typeof value === 'string' &&
        (!value.trim() ||
          [...value].length > schema.maxLength ||
          (schema.pattern && !new RegExp(schema.pattern).test(value)) ||
          (schema.enum && !schema.enum.includes(value))))
    ) {
      throw new Error(`Invalid ${option.name}.`);
    }
    result[option.name] = option.type === 'user' ? Object.freeze({ id: value }) : value;
  }
  return Object.freeze(result);
}

/** Tools prepare terminal UI actions; command results never enter model history. */
export function createCommandTools({ appContext }) {
  function commandTool([commandName, subcommand = null, confirm = false], mode) {
    const command = commands.get(commandName);
    const operation = subcommand ? command.subcommands.find((s) => s.name === subcommand) : command;
    const name = [commandName, subcommand].filter(Boolean).join('_').replaceAll('-', '_');
    // Only the helper accepts a search query. Slash command metadata stays unchanged.
    const teamList = name === 'team_list';
    const fields =
      mode === 'search'
        ? [queryOption]
        : teamList
          ? [...operation.options, queryOption]
          : operation.options;
    const bulkMembers = commandName === 'team' && ['add', 'remove', 'update'].includes(subcommand);
    const promotion = commandName === 'promote';
    const personTarget = bulkMembers || promotion;
    const delivery = teamList
      ? 'To search teams privately, pass the supplied team name or slug in query. Supports partial names and spelling suggestions. Omit query for the public team list in server conversations'
      : PUBLIC_READS.has(name)
        ? 'Replies publicly in server conversations'
        : commandName === 'record'
          ? 'Recording status and successful changes may be announced only in the meeting origin channel; other results are private'
          : 'Delivers a private result';
    const tool = {
      terminal: true,
      actionCount: (input) => (bulkMembers && Array.isArray(input?.user) ? input.user.length : 1),
      definition: {
        name,
        description: `${operation.description}. Authenticates the requesting user. ${delivery}${confirm ? ' after private user confirmation' : ''}. Include ALL requested actions in the same tool-call response, up to ${MAX_HELPER_ACTIONS} actions total, separately from the four document-tool calls allowed. ${bulkMembers ? 'Preserve the supplied team spelling. A single close match can be proposed privately for confirmation. Never guess a team. Accepts directory names, exact primary/registered alternate emails, combined name/email references, and explicit mention IDs, including people without Discord links. Pass EVERY requested member as an array in user for a bulk change; mixed references are allowed. Resolution is private and bounded; no candidates or email details are returned to the model. Ambiguous, missing, conflicting or duplicate targets withhold the entire proposal. Ask for more detail without listing candidates or guessing. ' : ''}${promotion ? 'Changes only the global access level (member < admin < superuser), never team roles or team-admin flags. Accepts a directory name, exact primary/registered alternate email, combined name/email reference, or explicit mention ID; call once per person. The requester is always the authenticated user; never supply their rank. Ambiguous, missing or ineligible targets withhold the proposal. Ask for more detail without listing candidates or guessing. ' : ''}If the full request exceeds the action limit or lacks required details, ask the user to split or clarify it; never propose only a subset. Finish any document searches or reads in earlier tool rounds; never mix them with command calls in the same response. Prepared batches end the assistant turn; command results are not returned to the model. If every preparation fails, explain the errors or ask for missing details without further tool calls.`,
        input_schema: {
          type: 'object',
          additionalProperties: false,
          properties: Object.fromEntries(
            fields.map((o) => [
              o.name,
              bulkMembers && o.name === 'user'
                ? {
                    anyOf: [
                      personReferenceSchema,
                      {
                        type: 'array',
                        minItems: 1,
                        maxItems: MAX_HELPER_ACTIONS,
                        uniqueItems: true,
                        items: personReferenceSchema,
                      },
                    ],
                    description:
                      'One person reference, or ALL requested person references for this team change.',
                  }
                : promotion && o.name === 'user'
                  ? personReferenceSchema
                  : optionSchema(o),
            ]),
          ),
          required: fields.filter((o) => o.required).map((o) => o.name),
        },
      },
      async run(input, { request, principal, withDeadline = (fn) => fn() }) {
        if (bulkMembers && Array.isArray(input?.user)) {
          let members;
          try {
            if (
              !input.user.length ||
              input.user.length > MAX_HELPER_ACTIONS ||
              JSON.stringify(input).length > 4000
            ) {
              throw new Error(`Supply 1–${MAX_HELPER_ACTIONS} distinct member references.`);
            }
            // Validate and copy the entire list before any authorization/label I/O.
            members = input.user.map((user) => {
              const member = { ...input, user };
              validatedOptions(member, operation.options, true);
              return member;
            });
            const normalized = members.map((member) =>
              JSON.stringify(validatePersonReference(member.user)),
            );
            if (new Set(normalized).size !== normalized.length)
              throw new Error('Duplicate member references. Nothing was changed.');
          } catch (error) {
            return { is_error: true, content: { error: error.message } };
          }
          const actions = [];
          for (const member of members) {
            const result = await tool.run(member, { request, principal, withDeadline });
            if (result.is_error || !result.action || result.action.clarifyTeam) return result;
            actions.push(result.action);
          }
          try {
            return {
              content: { status: 'confirmation_required' },
              action: combineHelperActions(actions),
            };
          } catch {
            return {
              is_error: true,
              content: {
                error:
                  'Multiple references select the same member and team. Nothing was changed; clarify the complete request.',
              },
            };
          }
        }
        let options;
        try {
          options = validatedOptions(input, fields, personTarget);
        } catch (error) {
          return { is_error: true, content: { error: error.message } };
        }
        if (
          subcommand === 'update' &&
          commandName === 'team' &&
          options.role === undefined &&
          options.team_admin === undefined
        ) {
          return {
            is_error: true,
            content: { error: 'Supply a team role or team-admin flag to update.' },
          };
        }
        if (!request?.discordUserId || !principal?.person?.id) {
          return { is_error: true, content: { error: 'Authenticated requester is required.' } };
        }
        let expiresAt = Date.now() + 120000;
        let search;
        let website;
        let target;
        let targetTeam;
        let teamSpelling;
        let targetMembership;
        let promotionTarget;
        let promotionApplied = false;
        const intent = Object.freeze({
          commandName,
          subcommand,
          get options() {
            return options;
          },
          discordUserId: request.discordUserId,
          discordHandle: request.discordHandle,
          discordGuildId: request.discordGuildId,
          discordChannelId: request.discordChannelId,
          channelUsedParent: Boolean(request.channelUsedParent),
          requireLinked: true,
          sharedHelp: commandName === 'help' && Boolean(request.discordGuildId),
          expectedPersonId: principal.person.id,
          get expiresAt() {
            return expiresAt;
          },
        });
        const check = async (checks = new Map()) =>
          checkOnce(checks, check, async () => {
            if (!appContext.helperToolsEnabled) throw new Error('Helper tools are disabled.');
            const result = await authorizeCommand(intent, { commands, appContext, checks });
            if (result.error)
              throw new Error('Your account or permissions no longer authorize this action.');
            if (request.checkSurface)
              await checkOnce(checks, request.checkSurface, request.checkSurface);
            if (Date.now() >= intent.expiresAt) throw new Error('This action expired. Ask again.');
            if (search) await search.check();
            if (website) await website.check();
            if (teamSpelling) {
              const suggestion = await suggestMembershipTeam(
                appContext.directory,
                teamSpelling,
                checks,
              );
              if (suggestion?.id !== targetTeam.id)
                throw new Error('The team suggestion changed. Ask again.');
            }
            if (target) {
              const currentPerson = await appContext.directory.getPerson(target.id);
              const currentTeam = await appContext.directory.getTeam(targetTeam.id);
              if (
                !currentPerson ||
                currentPerson.id !== target.id ||
                currentPerson.active === false ||
                currentPerson.display_name !== target.display_name ||
                currentPerson.primary_email !== target.primary_email ||
                !currentTeam ||
                currentTeam.id !== targetTeam.id ||
                currentTeam.active === false ||
                currentTeam.slug !== targetTeam.slug ||
                currentTeam.label !== targetTeam.label
              ) {
                throw new Error(
                  'The selected member or team changed. Ask again for a fresh preview.',
                );
              }
            }
            if (targetMembership) await appContext.teamService.checkMemberUpdate(targetMembership);
            // After a confirmed write, receipts recheck only the requester.
            if (promotionTarget && !promotionApplied)
              await appContext.promotionService.checkPromotion({
                caller: result.principal.person,
                expectedPerson: promotionTarget,
                level: options.level,
              });
            if (Date.now() >= intent.expiresAt) throw new Error('This action expired. Ask again.');
            return result.principal;
          });
        let caller;
        try {
          caller = (await withDeadline(() => check())).person;
        } catch {
          return {
            is_error: true,
            content: { error: 'This action is not available to your account.' },
          };
        }
        function privateSearch(filters) {
          search = createDirectorySearch(commandName, filters, caller.id, appContext.directory);
          const action = {
            userId: intent.discordUserId,
            confirm: false,
            publicRead: false,
            clarifyTeam: filters.clarify === true,
            summary: search.summary,
            check,
            setExpiresAt(value) {
              expiresAt = value;
            },
            async execute(checks = new Map()) {
              await action.check(checks);
              return search.execute();
            },
          };
          return { content: { status: 'private_result' }, action };
        }
        if (mode === 'search' || (teamList && options.query !== undefined))
          return privateSearch(options);
        if (mode === 'access') {
          try {
            website = await withDeadline((signal) =>
              prepareWebsiteAccess({
                commandName,
                subcommand,
                options,
                request,
                requesterId: caller.id,
                directory: appContext.directory,
                signal,
              }),
            );
            options = website.options;
            if (subcommand === 'list') return privateSearch(options);
          } catch {
            return {
              is_error: true,
              content: {
                error:
                  'Could not verify the access change. Ask Misty to search teams, CMS collections or recruitment departments first. Use a linked mention for grants and CMS revocations. For recruitment revocations, list grants and supply the original Misty person UUID. For ambiguous teams, use the full department UUID.',
              },
            };
          }
        }
        if (bulkMembers) {
          try {
            const person = await withDeadline(() =>
              resolvePersonTarget(appContext.directory, { reference: options.user }),
            );
            const teamInput = options.team.trim().toLowerCase();
            let team = await withDeadline(() => appContext.directory.getTeamBySlug(teamInput));
            // Only a definite miss permits a suggestion. An outage or retired
            // team must never redirect a membership change to another team.
            if (team === null && [...options.team].length <= 64) {
              team = await withDeadline(() =>
                suggestMembershipTeam(appContext.directory, teamInput),
              );
              if (!team) return privateSearch({ query: teamInput, clarify: true });
              teamSpelling = options.team;
            }
            if (!team || team.active === false) throw new Error('team unavailable');
            if (subcommand === 'update') {
              const prepared = await withDeadline(() =>
                appContext.teamService.prepareMemberUpdate({
                  personId: person.id,
                  teamId: team.id,
                }),
              );
              targetMembership = prepared.membership;
            }
            target = Object.freeze({
              id: person.id,
              display_name: person.display_name,
              primary_email: person.primary_email,
            });
            targetTeam = Object.freeze({ id: team.id, slug: team.slug, label: team.label });
            options = Object.freeze({
              ...options,
              user: Object.freeze({
                ...(options.user.id && { id: options.user.id }),
                personId: person.id,
              }),
              team: team.slug,
              teamId: team.id,
            });
          } catch (error) {
            return {
              is_error: true,
              content: {
                error:
                  error instanceof PersonResolutionError || error instanceof MembershipStateChanged
                    ? error.message
                    : 'The member or team could not be verified. Nothing was changed. Try again or clarify the complete request.',
              },
            };
          }
        }
        if (promotion) {
          try {
            promotionTarget = await withDeadline(() =>
              appContext.promotionService.preparePromotion({
                caller,
                reference: options.user,
                level: options.level,
              }),
            );
            options = Object.freeze({
              ...options,
              user: Object.freeze({
                ...(options.user.id && { id: options.user.id }),
                personId: promotionTarget.id,
              }),
            });
          } catch (error) {
            return {
              is_error: true,
              content: {
                error:
                  error instanceof PersonResolutionError || error instanceof PromotionRejected
                    ? error.message
                    : 'The member could not be verified. Nothing was changed. Try again or clarify the request.',
              },
            };
          }
        }
        // No model data can override the author, guild, channel or meeting target.
        const runMeeting = request.runMeeting;
        // Preparation decides whether to open a private interaction. The
        // recording adapter rechecks the exact origin/session when publishing.
        const publicRead = Boolean(
          request.discordGuildId &&
          (PUBLIC_READS.has(name) ||
            (name === 'record_status' &&
              request.recordingTextChannelId &&
              request.recordingTextChannelId === request.sourceChannelId)),
        );
        // Resolve display labels only after authorization, without performing a write.
        // The preview and execution both use the frozen, validated options.
        const people = {};
        if (target) people[target.id] = target;
        if (promotionTarget) people[promotionTarget.id] = promotionTarget;
        const readLabel = (read) =>
          withDeadline(async () => {
            try {
              return await read();
            } catch {
              return null;
            }
          });
        if (website?.member) people[website.member.id] = website.member;
        for (const option of operation.options) {
          if (
            !website &&
            !target &&
            !promotionTarget &&
            option.type === 'user' &&
            options[option.name]
          ) {
            const id = options[option.name].id;
            people[id] = await readLabel(() => appContext.directory.getPersonByDiscordId(id));
          }
        }
        const teamSlug = options.team ?? (commandName === 'team' ? options.slug : null);
        const team =
          website?.team ??
          targetTeam ??
          (teamSlug && !(commandName === 'team' && subcommand === 'create')
            ? await readLabel(() => appContext.directory.getTeamBySlug(teamSlug))
            : null);
        const action = {
          userId: intent.discordUserId,
          confirm,
          publicRead,
          ...(target && {
            membershipTarget: Object.freeze({ personId: target.id, teamId: targetTeam.id }),
          }),
          ...(promotionTarget && { promotionTarget: promotionTarget.id }),
          ...(website && { websiteTarget: website.target }),
          summary: renderActionSummary({
            website,
            teamSpelling,
            commandName,
            subcommand,
            operation,
            options,
            request,
            people,
            team,
            membership: targetMembership,
            promotion: promotionTarget,
          }),
          check,
          setExpiresAt(value) {
            expiresAt = value;
          },
          async execute(checks = new Map()) {
            await action.check(checks);
            if (commandName === 'record' || commandName === 'qna') {
              if (!runMeeting) return { content: 'Use this action in a server channel.' };
              return runMeeting({ commandName, subcommand, options }, checks);
            }
            const executionIntent = targetMembership
              ? {
                  ...intent,
                  options: {
                    ...options,
                    expectedMembership: targetMembership,
                    beforeMembershipWrite: () => action.check(new Map()),
                    onMembershipUpdated: (membership) => {
                      targetMembership = Object.freeze({ ...membership });
                    },
                  },
                }
              : promotionTarget
                ? {
                    ...intent,
                    options: {
                      ...options,
                      expectedPerson: promotionTarget,
                      beforePersonWrite: () => action.check(new Map()),
                      onPromoted: () => {
                        promotionApplied = true;
                      },
                    },
                  }
                : intent;
            const payload = await dispatch(executionIntent, { commands, appContext, checks });
            website?.onDispatched();
            return publicRead ? { ...payload, publicReply: { payload } } : payload;
          },
        };
        return {
          content: {
            status: confirm
              ? 'confirmation_required'
              : publicRead
                ? 'public_result'
                : 'private_result',
          },
          action,
        };
      },
    };
    return tool;
  }
  return [...OPERATIONS.map((spec) => commandTool(spec)), ...createWebsiteAccessTools(commandTool)];
}
