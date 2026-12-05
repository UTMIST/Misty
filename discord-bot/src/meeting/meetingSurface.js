import { traceMeetingDelivery } from './meetingDelivery.js';
import { randomUUID } from 'node:crypto';
import { createSubtitles } from './subtitles.js';
import { meetingFilename } from './meetingFilename.js';
import {
  meetingRecordNotice,
  pdfDeliveryNotices,
  unconfirmedStopNotice,
} from '../messages/meeting.js';

// Per-guild live-meeting lifecycle. Pure orchestration: all collaborators
// (transport client, recorder factory, poster) are injected. No discord.js
// import here — voiceChannel/textChannel are passed through opaquely.
export function createMeetingSurface({
  meetingClient,
  makeRecorder,
  poster,
  subtitleAdapter,
  setTimer = setTimeout,
  clearTimer = clearTimeout,
  // Tells the meeting's text channel that a recording died on its own. Without
  // it a dropped connection is invisible: the session is gone, /record status
  // says nothing is recording, and nobody knows the meeting was lost.
  notify = async () => {},
  deliverRecord,
  beginTrace,
  now = Date.now,
  genId = randomUUID,
}) {
  const sessions = new Map();
  const draining = new Map();

  function noteStartRejected(save = true, outcome = 'capture.start_denied') {
    const trace = beginTrace?.();
    trace?.mark(save ? 'record.saved_requested' : 'record.pdf_requested');
    trace?.mark(outcome);
  }

  if (!meetingClient) {
    return {
      noteStartRejected,
      start: ({ save } = {}) => {
        noteStartRejected(save, 'capture.start_failed');
        return { status: 'unconfigured' };
      },
      status: () => ({ status: 'not-recording' }),
      stop: async () => ({ status: 'not-recording' }),
      qna: async () => ({ status: 'unconfigured' }),
    };
  }

  // `requesterId` is the Discord user id of whoever started the recording. It's
  // stored on the session (not read off the stopping interaction) so the
  // minutes always @-mention the person who asked for them -- including when
  // the recording ends via auto-stop, where there's no interaction at all.
  async function start(request) {
    if (draining.has(request.guildId)) {
      noteStartRejected(request.save);
      return { status: 'stopping' };
    }
    if (sessions.has(request.guildId)) {
      noteStartRejected(request.save);
      return { status: 'already-recording' };
    }

    const sessionId = genId();
    const trace = beginTrace?.(sessionId);
    const { save = true } = request;
    trace?.mark(save ? 'record.saved_requested' : 'record.pdf_requested');
    let result;
    try {
      result = await startCapture(request, sessionId, trace);
    } finally {
      trace?.mark(result?.status === 'recording' ? 'capture.started' : 'capture.start_failed');
    }
    return result;
  }

  async function startCapture(
    { guildId, voiceChannel, textChannel, requesterId, name, save = true, subtitles = true },
    sessionId,
    trace,
  ) {
    const captions =
      subtitles && subtitleAdapter
        ? createSubtitles({
            sessionId,
            channel: textChannel,
            name,
            startedAt: now(),
            adapter: subtitleAdapter,
            notify,
            setTimer,
            clearTimer,
          })
        : null;
    // Both are read by teardown, which openStream can invoke before either has
    // been assigned -- hence `let ... = null` rather than a const below.
    let recorder = null;
    let stream = null;
    // A teardown can land BEFORE the session is registered (openStream may fail
    // synchronously). The sessionId guard alone no-ops there, and start() would
    // go on to register a session over an already-dead stream, so track the
    // request itself.
    let tornDown = false;
    let registered = false;

    // Idempotent teardown: if the guild's session has already been removed
    // (e.g. a normal stop() raced us, or this fires twice), this is a no-op.
    //
    // It MUST stop the recorder, not just close the stream. Leaving the voice
    // connection up means the bot sits in the channel holding open one receive
    // stream per speaker, while `sessions.delete` makes /record status report
    // nothing is recording and /record stop answer "no recording in progress"
    // -- so nothing short of a restart can remove it.
    const teardown = async (reason) => {
      if (tornDown) return;
      // Once registered, only the registered owner may tear down. A normal
      // stop() deletes the session and then closes the stream, which fires
      // onClose right back at us -- running on would stop an already-stopped
      // recorder and tell the channel the recording "died" seconds after its
      // minutes posted.
      if (registered && sessions.get(guildId)?.sessionId !== sessionId) return;
      tornDown = true;
      captions?.cancel();
      const wasRegistered = registered;
      if (wasRegistered) sessions.delete(guildId);
      try {
        if (recorder) await recorder.stop();
      } catch (err) {
        console.error(
          `meetingSurface: error stopping recorder during teardown for guild ${guildId}:`,
          err,
        );
      }
      try {
        if (stream) await stream.close();
      } catch (err) {
        console.error(
          `meetingSurface: error closing stream during teardown for guild ${guildId}:`,
          err,
        );
      }
      // Nothing to announce if the recording never started: start() returns
      // 'error' and the command reply already says so.
      if (!wasRegistered) return;
      await notify({
        channel: textChannel,
        content: `⚠️ The recording stopped unexpectedly (${reason}) and no minutes will be posted.`,
      }).catch((err) => console.error(`meetingSurface: teardown notify failed:`, err));
    };

    // An unexpected socket death does NOT mean the transcript is gone. The
    // service HOLDS a disconnected session for its disconnect grace period
    // precisely so it can still be finalized over HTTP, so try stop() -- which
    // POSTs /stop and posts the PDF -- before telling anyone the meeting was
    // lost. Tearing down immediately is what threw away two fully-transcribed
    // production meetings in one morning.
    const salvage = async (reason) => {
      if (tornDown) return;
      // Not registered yet (openStream failed synchronously, auth rejected, a
      // duplicate session id): there is no server-side session to finalize, and
      // teardown is also what flags start() to abort.
      if (!registered) return teardown(reason);
      if (session.phase === 'capturing') captions?.connectionLost();
      // A normal stop() closes the socket itself and has already deregistered
      // the session by the time this fires. Nothing to salvage, and re-running
      // would double-post the minutes.
      if (sessions.get(guildId)?.sessionId !== sessionId) return;

      await stop(guildId, 'capture.stream_lost');
    };

    stream = meetingClient.openStream(sessionId, {
      guildId,
      subtitles: Boolean(captions),
      onEvent: (event) => captions?.event(event),
      onError: () => salvage('connection error'),
      // A clean close counts too: an auth rejection, a duplicate session, or a
      // service redeploy all close the socket without an error, and every frame
      // after that is silently discarded by the client.
      onClose: () => salvage('connection closed'),
    });
    // openStream failed synchronously and teardown already ran -- but with no
    // `stream` to close yet, so close it here rather than registering it.
    if (tornDown) {
      await Promise.resolve(stream?.close()).catch(() => {});
      return { status: 'error' };
    }
    const participants = new Map();
    let captureAllowed = true;
    recorder = makeRecorder({
      sink: {
        ...stream,
        sendControl(control) {
          if (!captureAllowed) return;
          participants.set(control.speakerId, {
            discord_id: control.speakerId,
            display_name: control.displayName,
          });
          stream.sendControl(control);
        },
        sendFrame(...args) {
          if (captureAllowed) stream.sendFrame(...args);
        },
      },
      // The voice connection is gone for good (a 4014 park, or retries
      // exhausted). Audio already sent is fine -- the service has it -- so
      // FINALIZE rather than tear down: stop() posts minutes for what was
      // captured. Doing nothing meant capture silently stopped and /record stop
      // returned a truncated transcript with no hint anything was missing.
      onVoiceLost: () => {
        if (sessions.get(guildId)?.sessionId !== sessionId) return;
        notify({
          channel: textChannel,
          content:
            '⚠️ I lost the voice connection. Wrapping up the recording — the minutes will cover everything up to that point.',
        }).catch((err) => console.error('meetingSurface: voice-lost notify failed:', err));
        stop(guildId, 'capture.voice_lost').catch((err) => {
          console.error(
            `meetingSurface: finalize after voice loss failed for guild ${guildId}:`,
            err,
          );
        });
      },
    });

    // Register BEFORE awaiting the join, so a teardown firing mid-join can
    // actually find the session and tear it down (it keys off sessionId).
    const session = {
      phase: save || captions ? 'notice' : 'joining',
      trace,
      sessionId,
      stream,
      recorder,
      textChannel,
      voiceChannel,
      requesterId,
      name,
      captions,
      save,
      participants,
      recordVoiceChannelId: voiceChannel.id,
      stopCapture: () => {
        captureAllowed = false;
      },
      startedAt: null,
    };
    sessions.set(guildId, session);
    registered = true;

    // AWAIT the join. Returning "recording" before the voice connection is up
    // means a missing Connect permission, a full channel, or a 20s timeout is
    // reported to the user as success, and they only find out at /record stop.
    try {
      if (save || captions) {
        await notify({
          channel: textChannel,
          content: [
            '🔴 Recording is starting.',
            save &&
              'The full transcript and minutes will be saved as a Google Doc for the configured voice channel teams, or admins only if team access is unavailable.',
            captions &&
              'Finalized speech will be posted in a searchable Discord subtitle thread visible to members with access to its parent channel.',
            'Everyone present should consent. Ask the requester to stop or contact a Misty admin about removing saved records and Discord copies.',
          ]
            .filter(Boolean)
            .join(' '),
        });
        session.phase = 'joining';
        // A stop or disconnect can retire this session during the Discord send.
        if (sessions.get(guildId)?.sessionId !== sessionId) return { status: 'start-interrupted' };
      }
      await recorder.start(voiceChannel);
    } catch (err) {
      captions?.cancel();
      console.error(`meetingSurface: capture failed to start for guild ${guildId}:`, err);
      if (sessions.get(guildId) !== session) return { status: 'start-interrupted' };
      sessions.delete(guildId);
      await Promise.resolve(stream.close()).catch(() => {});
      return { status: session.phase === 'notice' ? 'notice-unconfirmed' : 'error' };
    }

    // A teardown may have removed us while we were joining.
    if (sessions.get(guildId)?.sessionId !== sessionId) return { status: 'start-interrupted' };

    session.startedAt = now();
    session.phase = 'capturing';
    captions?.activate();
    return { status: 'recording', sessionId };
  }

  function status(guildId) {
    const session = sessions.get(guildId);
    if (!session) return { status: 'not-recording' };
    if (session.phase !== 'capturing') return { status: 'starting' };
    return {
      status: 'recording',
      elapsedMs: now() - session.startedAt,
      ...(session.captions && { subtitleThreadId: session.captions.activeThreadId() }),
    };
  }

  // A snapshot of the guild's active recording, or null: its `sessionId`,
  // opaque `voiceChannel`, and origin `textChannelId`. The Discord adapter uses
  // these to auto-stop and bind public status to the meeting's audience.
  // All fields come from the single session source of truth so they can't drift;
  // treating the channel opaquely keeps this module free of discord.js.
  // The `sessionId` binds a scheduled auto-stop to a SPECIFIC recording, so a
  // timer from an already-ended session cannot stop a later one in the same guild.
  function activeSession(guildId) {
    const session = sessions.get(guildId);
    if (!session) return null;
    return {
      sessionId: session.sessionId,
      voiceChannel: session.voiceChannel,
      textChannelId: session.textChannel?.id,
    };
  }

  // A saved recording belongs to one channel audience. Close its forwarding
  // gate synchronously on a move, before recorder.stop() drains receive streams.
  // This prevents destination-channel audio entering the original team's Doc.
  function updateVoiceChannel(guildId, voiceChannel) {
    const tail = draining.get(guildId);
    if ((tail?.save || tail?.captions) && tail.recordVoiceChannelId !== voiceChannel.id)
      tail.stopCapture();
    const session = sessions.get(guildId);
    if (!session || session.voiceChannel.id === voiceChannel.id) return;
    session.voiceChannel = voiceChannel;
    if (!session.save && !session.captions) return;
    session.stopCapture();
    const stopping = stop(guildId, 'capture.moved');
    if (session.phase !== 'capturing') return stopping;
    notify({
      channel: session.textChannel,
      content:
        '⚠️ The recording ended because I moved voice channels. Start a new recording in the destination channel to continue there.',
    }).catch((err) => console.error('meetingSurface: channel-move notify failed:', err));
    return stopping;
  }

  async function stop(guildId, reason = 'capture.stop_requested') {
    const session = sessions.get(guildId);
    if (!session) return { status: 'not-recording' };

    // Remove the session BEFORE any awaits so a concurrent stop() call for
    // the same guild can't double-run the teardown below.
    sessions.delete(guildId);

    const { sessionId, trace, stream, recorder, textChannel, requesterId, name, startedAt } =
      session;
    // Discord reuses the guild connection until the recorder finishes its drain.
    async function releaseVoice() {
      draining.set(guildId, session);
      try {
        await recorder.stop();
      } finally {
        session.stopCapture();
        draining.delete(guildId);
      }
    }
    async function closeStream() {
      try {
        await stream.close();
      } catch {
        console.warn('Could not close the recording stream');
      }
    }
    if (session.phase !== 'capturing') {
      session.captions?.cancel();
      try {
        if (session.phase === 'joining') await releaseVoice();
      } catch {
        console.warn('Could not cleanly stop the interrupted voice join');
      } finally {
        await closeStream();
      }
      return { status: 'start-interrupted' };
    }
    trace?.mark(reason);
    async function deliverSavedRecord(record, hasPdf) {
      if (!session.save) return;
      let delivery;
      try {
        delivery = await deliverRecord?.(sessionId, trace);
      } catch {
        // Only a returned delivery outcome can establish a failed attempt.
        console.warn('Could not confirm meeting link delivery');
      }
      traceMeetingDelivery(trace, delivery, record?.status);
      const content = meetingRecordNotice(record, sessionId, delivery, hasPdf);
      if (content) {
        try {
          await notify({ channel: textChannel, content });
        } catch {
          trace?.mark('notice.error');
          console.warn('Could not deliver recording status notice');
        }
      }
    }

    async function pdfProblem(pdfDelivery) {
      if (reason !== 'capture.stop_requested') {
        await notify({ channel: textChannel, content: pdfDeliveryNotices[pdfDelivery] }).catch(() =>
          console.warn('Could not deliver PDF status notice'),
        );
      }
      return { status: 'stopped', pdfDelivery };
    }

    async function deliverPdf(report) {
      if (report.pdf_b64 === '') {
        trace?.mark('pdf.error');
        return pdfProblem('unavailable');
      }
      trace?.mark('pdf.posting');
      let pdf;
      try {
        pdf = await poster({ channel: textChannel, report, requesterId, name, startedAt });
      } catch {
        trace?.mark('pdf.error');
        return pdfProblem('failed');
      }
      if (pdf?.status !== 'posted') {
        trace?.mark('pdf.uncertain');
        return pdfProblem('uncertain');
      }
      trace?.mark('pdf.posted');
      return { status: 'stopped' };
    }

    try {
      // Order matters: finalize server-side (POST /stop) BEFORE closing the
      // WS. The service treats a WS disconnect with no prior /stop as an
      // abrupt-disconnect discard() (deregister + drop buffers, no
      // finalize) -- closing the WS first would race the session into being
      // discarded, so the subsequent /stop 404s and we lose the minutes.
      try {
        await releaseVoice();
        trace?.mark('capture.drained');
      } catch {
        trace?.mark('capture.drain_error');
        console.warn('Meeting voice drain failed; finalizing available audio');
      }
      // Then tell the service that was the last of the audio. This rides the
      // WS behind every frame already sent, so the service can wait for it
      // before finalizing instead of racing the tail. Without it, POST /stop
      // can finalize while the last frames are still in flight and the
      // transcript ends early. Best-effort: a failure here must not cost us
      // the minutes -- the service falls back to a timeout.
      try {
        await stream.endAudio();
      } catch (err) {
        trace?.mark('capture.end_signal_error');
        console.error(`meetingSurface: end-of-audio signal failed for guild ${guildId}:`, err);
      }
      const record = session.save
        ? {
            guild_id: guildId,
            text_channel_id: textChannel.id,
            voice_channel_id: session.recordVoiceChannelId,
            requester_discord_id: requesterId,
            started_at: new Date(startedAt).toISOString(),
            participants: [...session.participants.values()],
          }
        : undefined;
      const report = await meetingClient.stop(
        sessionId,
        {
          title: name,
          ...(record ? { record } : {}),
        },
        trace,
      );
      const [pdf, notice] = await Promise.allSettled([
        deliverPdf(report),
        deliverSavedRecord(report.record, report.pdf_b64 !== ''),
      ]);
      if (notice.status === 'rejected') console.warn('Could not report saved meeting status');
      if (pdf.status === 'rejected') throw pdf.reason;
      return pdf.value;
    } catch (err) {
      console.error(`meetingSurface: error stopping meeting for guild ${guildId}:`, err);
      session.captions?.connectionLost();
      if (reason !== 'capture.stop_requested') {
        await notify({ channel: textChannel, content: unconfirmedStopNotice(sessionId) }).catch(
          () => console.warn('Could not deliver recording status notice'),
        );
      }
      return { status: 'error' };
    } finally {
      await session.captions?.finish();
      // Close regardless of outcome so a failed recorder.stop()/finalize
      // never leaves the WS connected to the meeting service.
      await closeStream();
    }
  }

  async function qna({ guildId, channelId, question }) {
    const session = sessions.get(guildId);
    if (!session) return { status: 'not-recording' };
    const recordingChannelId = session.textChannel?.id;
    if (!recordingChannelId || recordingChannelId !== channelId) {
      return { status: 'wrong-channel', channelId: recordingChannelId };
    }
    if (session.phase !== 'capturing') return { status: 'starting' };
    // Capture this session before awaiting: stopping/new recording must never
    // redirect an accepted question to another meeting in the same guild.
    const meetingName = meetingFilename(session.name, session.startedAt);
    const response = await meetingClient.qna(session.sessionId, question);
    return { status: 'answered', response, meetingName };
  }

  return { start, noteStartRejected, status, stop, activeSession, updateVoiceChannel, qna };
}
