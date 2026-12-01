import { Client, GatewayIntentBits, Partials } from 'discord.js';
import { loadConfig } from './config.js';
import { createAppContext } from './context.js';
import { commands } from './commands/index.js';
import { startHealthServer } from './healthServer.js';
import { wireDiscordClient } from './adapters/discord/index.js';
import {
  makeAttachmentPoster,
  makeChannelNotifier,
  makeMeetingLinkPoster,
  meetingRequestTransport,
} from './adapters/discord/meetingPosts.js';
import { startMeetingDelivery } from './meeting/meetingDelivery.js';
import { runtimeMode } from './runtimeMode.js';

async function main() {
  const mode = runtimeMode();
  const enableDiscord = mode !== 'idle' && process.env.ENABLE_DISCORD !== 'false';
  const enableWeb = process.env.ENABLE_WEB === 'true';
  if (mode === 'idle' && !enableWeb) {
    await startHealthServer(null, process.env.PORT || 3002);
    console.log(
      'Discord disabled in this Railway environment. Liveness is available; gateway readiness remains unavailable.',
    );
    return;
  }
  if (mode === 'preview') {
    // This PR adds the singleton-volume requirement to dev only. Applying it
    // to existing staging/production needs a coordinated infrastructure change;
    // their rollout behavior is intentionally outside this preview feature.
    if (!process.env.RAILWAY_VOLUME_MOUNT_PATH) {
      throw new Error('dev requires a Railway volume to prevent overlapping bot deployments.');
    }
    if (!enableDiscord || enableWeb) {
      throw new Error('dev requires ENABLE_DISCORD=true and ENABLE_WEB=false.');
    }
  }
  const config = loadConfig();
  // Inject the Discord attachment poster here (not inside context.js) so
  // context.js stays surface-agnostic — index.js is one of the few modules
  // allowed to import from adapters/discord/.
  // The callback closes over the client assigned below, before any recording
  // or recovery can run. Web-only mode never starts Discord delivery.
  let client;
  const appContext = createAppContext(config, {
    poster: makeAttachmentPoster(),
    notify: makeChannelNotifier(),
    postMeetingLink: enableDiscord ? (record) => makeMeetingLinkPoster(client)(record) : undefined,
  });

  if (enableDiscord) {
    // MessageContent is required to pass full helper-thread history to the LLM.
    // Discord always exposes content for direct mentions, but otherwise sends
    // an empty string unless this privileged intent is enabled both here and in
    // the application's Developer Portal settings.
    client = new Client({
      rest: { makeRequest: meetingRequestTransport() },
      intents: [
        GatewayIntentBits.Guilds,
        GatewayIntentBits.GuildMessages,
        GatewayIntentBits.MessageContent,
        GatewayIntentBits.DirectMessages,
        GatewayIntentBits.GuildVoiceStates,
      ],
      partials: [Partials.Channel],
    });
    wireDiscordClient(client, { commands, appContext });
    client.once('clientReady', (c) => console.log(`Bot ready as ${c.user.tag}`));
    client.once('clientReady', () => startMeetingDelivery(appContext.meetingDelivery));
    await startHealthServer(client, process.env.PORT || 3002);
    await client.login(config.discordToken).catch((err) => {
      console.error('Discord login failed:', err.message);
      process.exit(1);
    });
  }

  if (enableWeb) {
    const { ensureDevSpoofScope } = await import('./startupGuard.js');
    try {
      await ensureDevSpoofScope(appContext);
    } catch (e) {
      console.error(e.message);
      process.exit(2);
    }
    const { startWebServer } = await import('./web/server.js');
    const port = Number(process.env.WEB_PORT || 3001);
    await startWebServer({ commands, appContext, port });
    // Unknown Railway environments disable the gateway only. Expose liveness
    // after the requested playground and its dev:spoof guard have started.
    if (mode === 'idle') await startHealthServer(null, process.env.PORT || 3002);
  }

  if (!enableDiscord && !enableWeb) {
    console.error('No surface enabled. Set ENABLE_DISCORD=true or ENABLE_WEB=true.');
    process.exit(2);
  }
}

main().catch((err) => {
  console.error('Fatal:', err);
  process.exit(1);
});
