import WsWebSocket from 'ws';
import { createHttpClient } from '../clients/httpClient.js';

export class MeetingUnavailable extends Error {
  constructor(message) {
    super(message);
    this.name = 'MeetingUnavailable';
  }
}

export class MeetingQnaError extends MeetingUnavailable {
  constructor(status) {
    super(`Meeting Q&A failed (${status})`);
    this.name = 'MeetingQnaError';
    this.status = status;
  }
}

// Measurement spike (#334). `detail` is the service's own content-free text: a
// provider error code at most.
export class SpeechSpikeError extends MeetingUnavailable {
  constructor(status, detail = '') {
    super(`Speech spike failed (${status})`);
    this.name = 'SpeechSpikeError';
    this.status = status;
    this.detail = detail;
  }
}

function validQnaResponse(data) {
  return (
    data &&
    typeof data.answer === 'string' &&
    data.answer.trim().length > 0 &&
    Number.isSafeInteger(data.window_start_ms) &&
    data.window_start_ms >= 0 &&
    Number.isSafeInteger(data.window_end_ms) &&
    data.window_end_ms >= data.window_start_ms &&
    typeof data.shortened === 'boolean' &&
    Array.isArray(data.references) &&
    data.references.length <= 3 &&
    data.references.every(
      (ref) =>
        ref &&
        typeof ref.speaker === 'string' &&
        Number.isSafeInteger(ref.start_ms) &&
        ref.start_ms >= data.window_start_ms &&
        ref.start_ms <= data.window_end_ms,
    )
  );
}

// Transport client for the internal meeting service: a WebSocket audio/control
// stream plus a small HTTP surface (transcript/stop). Pure transport — no
// discord.js here; the binary frame layout below MUST byte-match the
// service's parser (2-byte BE speaker_id length, speaker_id utf8, 8-byte BE
// ts_ms, remaining bytes = opus payload).
export function createMeetingClient({
  baseUrl,
  wsUrl,
  apiKey,
  WebSocketImpl = WsWebSocket,
  fetchImpl = fetch,
  beginTrace,
  qnaTimeoutMs = 75_000,
}) {
  const http = createHttpClient({ baseUrl, headers: { 'X-API-Key': apiKey }, fetchImpl });

  function encodeFrame(speakerId, tsMs, opusBuffer) {
    const id = Buffer.from(speakerId, 'utf8');
    const head = Buffer.allocUnsafe(2);
    head.writeUInt16BE(id.length, 0);
    const ts = Buffer.alloc(8);
    ts.writeBigUInt64BE(BigInt(tsMs), 0);
    return Buffer.concat([head, id, ts, opusBuffer]);
  }

  function openStream(sessionId, { guildId, onError, onClose }) {
    // The API key is intentionally NOT put in the URL (query strings leak into
    // access/proxy logs). Instead we rely on the service's first-text-frame
    // auth fallback: connect with no `key` query param, then send exactly one
    // text frame `{"key": "..."}` as the very first message once the socket
    // opens, before anything else (see services/meeting's
    // src/api/routers/meetings.py `_authenticate_ws`/`stream_meeting`).
    const url = `${wsUrl}/meetings/${sessionId}/stream?guild_id=${encodeURIComponent(guildId)}`;
    const ws = new WebSocketImpl(url);

    let open = false;
    let dead = false;
    let closing = false;
    const queue = [];
    let finishRegistration;
    const registration = new Promise((resolve) => (finishRegistration = resolve));
    const onMessage = (event) => {
      if ((event.data ?? event).toString() === 'session_ready') finishRegistration(true);
    };

    const onErrorEvent = (e) => {
      if (dead) return;
      dead = true;
      finishRegistration(false);
      queue.length = 0;
      console.error('meeting stream error:', e?.message ?? e);
      try {
        onError?.(e);
      } catch (cbErr) {
        console.error('meeting stream onError callback failed:', cbErr);
      }
    };
    // `ws.on('close', code, reason)` and addEventListener's CloseEvent carry
    // the same two fields in different shapes; openStream registers whichever
    // the impl supports, so normalize both rather than depending on one.
    const closeInfo = (codeOrEvent, reasonArg) => {
      const isEvent = codeOrEvent !== null && typeof codeOrEvent === 'object';
      const code = isEvent ? codeOrEvent.code : codeOrEvent;
      const rawReason = isEvent ? codeOrEvent.reason : reasonArg;
      const reason = rawReason?.toString?.() ?? '';
      return { code: code ?? 'unknown', reason: reason || '(none)' };
    };

    const onCloseEvent = (codeOrEvent, reasonArg) => {
      // A clean close is just as fatal as an error: every frame after this is
      // dropped by dispatch() below, silently. The surface needs to know so it
      // can stop the recorder rather than keep capturing into a dead socket.
      if (dead) return;
      dead = true;
      finishRegistration(false);
      queue.length = 0;
      // ALWAYS log the close code. It is the only thing that says why a live
      // recording dropped, and discarding it here is what made two production
      // meetings fail with no diagnosable cause on either side of the wire.
      const { code, reason } = closeInfo(codeOrEvent, reasonArg);
      console.error(
        `meeting stream closed for session ${sessionId}: code=${code} reason=${reason}`,
      );
      try {
        onClose?.({ code, reason });
      } catch (cbErr) {
        console.error('meeting stream onClose callback failed:', cbErr);
      }
    };

    const send = (data) => {
      try {
        ws.send(data);
        return true;
      } catch (error) {
        onErrorEvent(error);
        return false;
      }
    };
    const onOpen = () => {
      if (dead || closing) return;
      open = true;
      // Authenticate before releasing any queued control or audio frames.
      if (!send(JSON.stringify({ key: apiKey, request_ready: true }))) return;
      for (const data of queue.splice(0)) {
        if (!send(data)) break;
      }
    };

    if (typeof ws.addEventListener === 'function') {
      ws.addEventListener('message', onMessage);
      ws.addEventListener('open', onOpen);
      ws.addEventListener('error', onErrorEvent);
      ws.addEventListener('close', onCloseEvent);
    } else if (typeof ws.on === 'function') {
      ws.on('message', onMessage);
      ws.on('open', onOpen);
      ws.on('error', onErrorEvent);
      ws.on('close', onCloseEvent);
    }

    const dispatch = (data) => {
      if (dead || closing || ws.readyState >= WebSocketImpl.CLOSING) return false;
      if (open) return send(data);
      queue.push(data);
      return true;
    };

    return {
      sendControl({ speakerId, displayName }) {
        dispatch(JSON.stringify({ speaker_id: speakerId, display_name: displayName }));
      },
      sendFrame(speakerId, tsMs, opusBuffer) {
        dispatch(encodeFrame(speakerId, tsMs, opusBuffer));
      },
      // Tell the service every audio frame has been sent. Goes through the same
      // dispatch path as the audio, so the socket delivers it AFTER all of it —
      // which is what lets the service use it as a barrier and stop finalizing
      // the meeting while the tail is still in flight.
      endAudio() {
        if (!dispatch(JSON.stringify({ end_of_audio: true }))) {
          throw new MeetingUnavailable('end-of-audio signal could not be sent');
        }
        // The HTTP stop and WS handshake use different connections. An older
        // service accepts audio but never sends a registration receipt.
        let timer;
        const fallback = new Promise((resolve) => {
          timer = setTimeout(() => resolve(open && !dead && !closing), 5000);
          timer.unref?.();
        });
        return Promise.race([registration, fallback])
          .then((ready) => {
            if (!ready) throw new MeetingUnavailable('meeting stream registration interrupted');
          })
          .finally(() => clearTimeout(timer));
      },
      close() {
        closing = true;
        finishRegistration(false);
        queue.length = 0;
        ws.close();
      },
    };
  }

  async function getTranscript(sessionId) {
    let resp;
    try {
      resp = await http.send(`/meetings/${sessionId}/transcript`);
    } catch {
      throw new MeetingUnavailable('network error reaching meeting service');
    }
    if (!resp.ok) throw new MeetingUnavailable(`meeting service returned ${resp.status}`);
    try {
      return await resp.json();
    } catch {
      throw new MeetingUnavailable('malformed meeting service response');
    }
  }

  async function stop(sessionId, { title, record } = {}, parent) {
    const span = parent?.child() ?? beginTrace?.(sessionId);
    span?.mark('stop.request');
    let resp;
    try {
      resp = await fetchImpl(`${baseUrl}/meetings/${sessionId}/stop`, {
        method: 'POST',
        headers: {
          'X-API-Key': apiKey,
          'Content-Type': 'application/json',
          ...(span && { traceparent: span.traceparent }),
          ...(span?.traffic && { 'x-misty-traffic': span.traffic }),
        },
        redirect: 'error',
        body: JSON.stringify({ ...(title ? { title } : {}), ...(record ? { record } : {}) }),
      });
    } catch {
      span?.mark('stop.error');
      throw new MeetingUnavailable('network error reaching meeting service');
    }
    if (!resp.ok) {
      span?.mark('stop.error');
      throw new MeetingUnavailable(`meeting service returned ${resp.status}`);
    }
    try {
      const report = await resp.json();
      if (!report || typeof report !== 'object' || Array.isArray(report)) {
        throw new Error('missing meeting report');
      }
      if (span) {
        const drain = report?.audio_drain;
        const observed = ['confirmed', 'timed_out', 'disconnected'].includes(drain)
          ? drain
          : 'unknown';
        span.mark(`stop.drain_${observed}`);
        span.mark('stop.response');
      }
      return report;
    } catch {
      span?.mark('stop.error');
      throw new MeetingUnavailable('malformed meeting service response');
    }
  }

  async function qna(sessionId, question) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), qnaTimeoutMs);
    try {
      const resp = await http.send(`/meetings/${sessionId}/qna`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ question }),
        signal: controller.signal,
      });
      if (!resp.ok) throw new MeetingQnaError(resp.status);
      let data;
      try {
        data = await resp.json();
      } catch {
        throw new MeetingQnaError(controller.signal.aborted ? 504 : 502);
      }
      if (!validQnaResponse(data)) throw new MeetingQnaError(502);
      return data;
    } catch (error) {
      if (error instanceof MeetingQnaError) throw error;
      throw new MeetingQnaError(controller.signal.aborted ? 504 : 503);
    } finally {
      clearTimeout(timer);
    }
  }

  // Measurement spike (#334): one FIXED synthetic sentence, chosen by index,
  // as Ogg Opus bytes plus the service's content-free timing headers.
  async function speechSpike({ sentence, voice }) {
    let resp;
    try {
      resp = await http.send('/spike/speech', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ sentence, voice }),
      });
    } catch {
      throw new SpeechSpikeError(503);
    }
    if (!resp.ok) {
      const detail = await resp
        .json()
        .then((body) => body?.detail)
        .catch(() => null);
      throw new SpeechSpikeError(
        resp.status,
        typeof detail === 'string' && /^[\w .:-]{1,120}$/.test(detail) ? detail : '',
      );
    }
    const number = (name) => {
      const raw = resp.headers.get(name);
      return raw !== null && /^\d{1,9}$/.test(raw) ? Number(raw) : null;
    };
    const packetUs = (resp.headers.get('x-speech-packet-us') ?? '')
      .split(',')
      .filter((part) => /^\d{1,9}$/.test(part))
      .map(Number);
    return {
      audio: Buffer.from(await resp.arrayBuffer()),
      firstByteMs: number('x-speech-first-byte-ms'),
      totalMs: number('x-speech-total-ms'),
      characters: number('x-speech-characters'),
      audioMs: number('x-speech-audio-ms'),
      packets: number('x-speech-packets'),
      packetUs,
      channels: number('x-speech-channels'),
    };
  }

  // Measurement spike (#334): how much silence the service may add after a
  // pause, for speakers first heard from now on. Returns the value it set.
  async function trailingSilenceSpike({ ms }) {
    let resp;
    try {
      resp = await http.send('/spike/trailing-silence', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ms }),
      });
    } catch {
      throw new SpeechSpikeError(503);
    }
    if (!resp.ok) throw new SpeechSpikeError(resp.status);
    const body = await resp.json().catch(() => null);
    if (!Number.isSafeInteger(body?.ms)) throw new SpeechSpikeError(502);
    return body.ms;
  }

  return { encodeFrame, openStream, getTranscript, stop, qna, speechSpike, trailingSilenceSpike };
}
