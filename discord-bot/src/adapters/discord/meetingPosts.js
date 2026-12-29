import { AsyncLocalStorage } from 'node:async_hooks';
import { createHash } from 'node:crypto';
import {
  AttachmentBuilder,
  DefaultRestOptions,
  MessageFlags,
  PermissionFlagsBits,
} from 'discord.js';
import { sendDiscordMessage } from './messages.js';
import { meetingFilename } from '../../meeting/meetingFilename.js';
import { meetingLinkMessage } from '../../messages/meeting.js';

// Discord.js retries connection resets, timeouts and 5xx responses inside one
// channel.send()/message.edit(). Keep its shared rate-limit queue and allow a
// 429 retry, but never send a second write after the first could have committed.
const meetingWrite = new AsyncLocalStorage();

export function meetingRequestTransport(makeRequest = DefaultRestOptions.makeRequest) {
  return async (url, options) => {
    const write = meetingWrite.getStore();
    if (!write) return makeRequest(url, options);
    if (write.uncertain) throw new Error('Meeting message delivery is unconfirmed');
    try {
      const response = await makeRequest(url, options);
      write.uncertain = response.status >= 500;
      return response;
    } catch (error) {
      write.uncertain = true;
      throw error;
    }
  };
}

// The SDK exposes HTTP status on explicit Discord rejections. A timeout,
// server error or transport exception can follow a committed message.
function discordRejectedWrite(error) {
  return error?.status >= 400 && error.status < 500 && error.status !== 408;
}

/** Post to the recorded destination, recovering a previous notification where possible. */
export function makeMeetingLinkPoster(client) {
  return async (record, onSendAcknowledged, supportRef) => {
    if (
      !/^[0-9a-f-]{36}$/i.test(record.meeting_id ?? '') ||
      !/^\d{1,20}$/.test(record.guild_id ?? '') ||
      !/^\d{1,20}$/.test(record.text_channel_id ?? '') ||
      !/^[A-Za-z0-9_-]{1,200}$/.test(record.google_document_id ?? '') ||
      record.doc_url !== `https://docs.google.com/document/d/${record.google_document_id}/edit` ||
      record.persistence_status !== 'saved' ||
      record.removed_at ||
      record.delivery_status === 'disabled'
    ) {
      throw new Error('invalid saved meeting reference');
    }
    // The authenticated record's exact launch channel is the notice audience.
    // Fetch it again, even after restart. Never fall back from a private thread
    // to its parent, another text channel, or the stopping command's channel.
    const channel = await client.channels.fetch(record.text_channel_id, { force: true });
    if (
      !channel ||
      channel.id !== record.text_channel_id ||
      channel.guildId !== record.guild_id ||
      !channel.isTextBased() ||
      !channel.messages ||
      !client.user?.id
    ) {
      throw new Error('meeting destination unavailable');
    }

    // Discord can return a successful empty history when Read Message History
    // is denied. Verify effective channel permissions before interpreting any
    // fetch (including a missing receipt) as permission to send a replacement.
    const member = await channel.guild.members.fetchMe({ force: true });
    const permissions = channel.permissionsFor(member);
    if (
      !permissions?.has([PermissionFlagsBits.ViewChannel, PermissionFlagsBits.ReadMessageHistory])
    ) {
      throw new Error('meeting history access unavailable');
    }

    let message;
    if (record.discord_message_id) {
      try {
        message = await channel.messages.fetch({
          message: record.discord_message_id,
          force: true,
          cache: false,
        });
      } catch (error) {
        // Only a confirmed deletion permits replacement. Permission/network
        // failures must not turn an edit into a duplicate send.
        if (error.code !== 10008) throw error;
      }
    }
    const marker = `Meeting ID: \`${record.meeting_id}\``;
    if (!message) {
      // Covers send-success/PATCH-failure and ambiguous sends across restarts.
      // Read failure stops delivery: we cannot safely assume no message exists.
      const started = Date.parse(record.started_at);
      let before;
      do {
        const page = await channel.messages.fetch({ limit: 100, cache: false, before });
        message = page.find(
          (item) => item.author.id === client.user.id && item.content.endsWith(marker),
        );
        if (message || page.size !== 100) break;
        const oldest = page.last();
        if (oldest.createdTimestamp < started) break;
        if (before && BigInt(oldest.id) >= BigInt(before)) {
          throw new Error('meeting history cursor did not advance');
        }
        before = oldest.id;
      } while (before);
    }
    if (message && (message.author.id !== client.user.id || !message.content.endsWith(marker))) {
      throw new Error('meeting notification receipt mismatch');
    }
    const payload = meetingLinkMessage(record, { editing: Boolean(message), supportRef });
    if (message && message.content === payload.content) return message.id;
    // Older notices may need their title or audience label refreshed even
    // though members already received the canonical link for this recording.
    const existingLink = message?.content
      .split('\n')
      .includes(`Saved Google Doc with minutes and the full transcript: <${record.doc_url}>`);
    try {
      if (message) {
        const edited = await meetingWrite.run({}, () =>
          message.edit({
            ...payload,
            flags: MessageFlags.SuppressEmbeds,
          }),
        );
        if (edited?.id !== message.id || edited?.content !== payload.content) {
          return existingLink ? { refreshPending: true, messageId: message.id } : null;
        }
      } else {
        message = await meetingWrite.run({}, () =>
          channel.send({
            ...payload,
            flags: MessageFlags.SuppressEmbeds,
            nonce: createHash('sha256').update(record.meeting_id).digest('hex').slice(0, 25),
            enforceNonce: true,
          }),
        );
        if (!message?.id || message.content !== payload.content) return null;
        onSendAcknowledged?.();
      }
      return message?.id ?? null;
    } catch (error) {
      if (existingLink) return { refreshPending: true, messageId: message.id };
      if (discordRejectedWrite(error)) throw error;
      return null;
    }
  };
}

// The caller decides whether a failed notice prevents capture or is best effort.
export function makeChannelNotifier() {
  return async ({ channel, content }) => {
    try {
      await sendDiscordMessage(
        async (part) => {
          const receipt = await meetingWrite.run({}, () => channel.send(part));
          if (!receipt?.id || receipt.content !== part.content) {
            throw new Error('Meeting notice delivery is unconfirmed');
          }
        },
        { content },
        discordRejectedWrite,
      );
    } catch {
      throw new Error('Could not deliver meeting notice');
    }
  };
}

// Decode and post the minutes PDF, mentioning the requester. Posting failures
// propagate so the stop path can report that the minutes could not be delivered.
export function makeAttachmentPoster() {
  return async ({ channel, report, requesterId, name, startedAt }) => {
    try {
      const filename = meetingFilename(name, startedAt);
      const bytes = Buffer.from(report.pdf_b64, 'base64');
      if (!bytes.length) throw new Error('Meeting report contains an empty PDF');
      const pdfFile = new AttachmentBuilder(bytes, { name: filename });
      // No requesterId (e.g. a recording started before this field existed, or
      // any path that couldn't resolve one) => post unaddressed rather than
      // dropping the minutes.
      const content = requesterId ? `<@${requesterId}> 📄 Meeting minutes` : '📄 Meeting minutes';
      let receipt;
      await sendDiscordMessage(
        async (part) => {
          if (!part.files) return meetingWrite.run({}, () => channel.send(part)); // Existing rejection fallback.
          try {
            receipt = await meetingWrite.run({}, () => channel.send(part));
          } catch (error) {
            if (discordRejectedWrite(error)) throw error;
            // The attachment could already be visible. Skip the failure fallback.
          }
        },
        { content, files: [pdfFile] },
      );
      const attachments = receipt?.attachments;
      const confirmed =
        receipt?.id &&
        attachments?.size === 1 &&
        attachments.values().next().value?.size === bytes.length;
      return { status: confirmed ? 'posted' : 'uncertain' };
    } catch (e) {
      console.error('meeting minutes post failed');
      throw e;
    }
  };
}

export function makeMeetingPosters(client) {
  return {
    poster: makeAttachmentPoster(),
    notify: makeChannelNotifier(),
    postMeetingLink: client ? makeMeetingLinkPoster(client) : undefined,
  };
}
