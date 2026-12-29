import { Client, GatewayIntentBits, Partials } from 'discord.js';
import { loadConfig } from './config.js';
import { createAppContext } from './context.js';
import { commands } from './commands/index.js';
import { startHealthServer } from './healthServer.js';
import { wireDiscordClient } from './adapters/discord/index.js';
import { makeMeetingPosters, meetingRequestTransport } from './adapters/discord/meetingPosts.js';
import { startMeetingDelivery } from './meeting/meetingDelivery.js';
import { flushTelemetry } from './otel.js';
import { runtimeMode } from './runtimeMode.js';

async function main() {
  const mode = runtimeMode();
  if (mode === 'idle') {
    await startHealthServer(null, process.env.PORT || 3002);
    console.log(
      'Discord disabled in this Railway environment. Liveness is available; gateway readiness remains unavailable.',
    );
    return;
  }
  if (mode === 'preview' && !process.env.RAILWAY_VOLUME_MOUNT_PATH) {
    throw new Error('dev requires a Railway volume to prevent overlapping bot deployments.');
  }
  if (process.env.ENABLE_DISCORD === 'false') {
    console.error('Discord is disabled by ENABLE_DISCORD=false.');
    process.exit(2);
  }

  const config = loadConfig();
  // MessageContent is required to pass full helper-thread history to the LLM.
  // Discord only sends that content when the privileged intent is enabled.
  const client = new Client({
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
  const appContext = createAppContext(config, makeMeetingPosters(client));
  wireDiscordClient(client, { commands, appContext });
  client.once('clientReady', (c) => console.log(`Bot ready as ${c.user.tag}`));
  client.once('clientReady', () => startMeetingDelivery(appContext.meetingDelivery));
  await startHealthServer(client, process.env.PORT || 3002);
  await client.login(config.discordToken).catch((err) => {
    console.error('Discord login failed:', err.message);
    process.exit(1);
  });
}

// Railway terminates the process on rollout. Give already completed SDK batches
// a bounded opportunity to leave, then preserve the original signal exit.
for (const signal of ['SIGTERM', 'SIGINT']) {
  process.once(signal, () => {
    const finish = () => process.kill(process.pid, signal);
    const timer = setTimeout(finish, 500);
    void flushTelemetry()
      .catch(() => {})
      .finally(() => {
        clearTimeout(timer);
        finish();
      });
  });
}

main().catch((err) => {
  console.error('Fatal:', err);
  process.exit(1);
});
