import { test } from 'node:test';
import assert from 'node:assert/strict';
import { Client, TextChannel } from 'discord.js';
import {
  makeAttachmentPoster,
  makeChannelNotifier,
  meetingRequestTransport,
} from '../src/adapters/discord/meetingPosts.js';

function fakeChannel({ sendImpl } = {}) {
  const calls = [];
  return {
    calls,
    send:
      sendImpl ??
      (async (payload) => {
        calls.push(payload);
        return payload;
      }),
  };
}

test('poster posts a PDF attachment decoded from pdf_b64', async () => {
  const poster = makeAttachmentPoster();
  const pdfBytes = Buffer.from('%PDF-fake-content');
  const channel = fakeChannel();
  await poster({
    channel,
    report: { pdf_b64: pdfBytes.toString('base64') },
    startedAt: Date.UTC(2026, 9, 4, 23, 30),
  });

  assert.equal(channel.calls.length, 1);
  const { files } = channel.calls[0];
  assert.equal(files.length, 1);
  assert.equal(files[0].name, 'meeting_2026-10-04_1930.pdf');
  assert.ok(Buffer.from(files[0].attachment).equals(pdfBytes));
});

test('poster never attaches audio, even if the report still carries some', async () => {
  const poster = makeAttachmentPoster();
  const pdfBytes = Buffer.from('pdf-bytes');
  const channel = fakeChannel();
  await poster({
    channel,
    report: {
      pdf_b64: pdfBytes.toString('base64'),
      audio_b64: Buffer.from('audio-bytes').toString('base64'),
    },
    name: 'Sponsorship / Sync: Q4',
    startedAt: Date.UTC(2026, 9, 4, 23, 30),
  });

  const { files } = channel.calls[0];
  assert.equal(files.length, 1);
  assert.equal(files[0].name, 'Sponsorship Sync Q4_2026-10-04_1930.pdf');
});

test('poster collapses whitespace and falls back when a name sanitizes empty', async () => {
  const poster = makeAttachmentPoster();
  const channel = fakeChannel();
  await poster({
    channel,
    report: { pdf_b64: Buffer.from('pdf').toString('base64') },
    name: '  <>:"/\\\\|?*  ',
    startedAt: Date.UTC(2026, 9, 4, 23, 30),
  });

  assert.equal(channel.calls[0].files[0].name, 'meeting_2026-10-04_1930.pdf');
});

test('poster mentions the member who started the recording', async () => {
  const poster = makeAttachmentPoster();
  const channel = fakeChannel();
  await poster({
    channel,
    report: { pdf_b64: Buffer.from('pdf').toString('base64') },
    requesterId: '424242',
  });

  assert.equal(channel.calls.length, 1);
  assert.match(channel.calls[0].content, /<@424242>/);
});

test('poster posts without a mention when the requester is unknown', async () => {
  const poster = makeAttachmentPoster();
  const channel = fakeChannel();
  await poster({ channel, report: { pdf_b64: Buffer.from('pdf').toString('base64') } });

  assert.equal(channel.calls.length, 1);
  assert.doesNotMatch(channel.calls[0].content, /<@/);
});

test('a failed send surfaces instead of being swallowed', async () => {
  // The service destroys the session as soon as it responds, so a failed send
  // means the minutes are gone permanently. Swallowing it told the user
  // "minutes will post here shortly" for a meeting that no longer exists.
  const poster = makeAttachmentPoster();
  const channel = {
    send: async () => {
      throw Object.assign(new Error('missing permissions'), { status: 403 });
    },
  };
  const originalError = console.error;
  console.error = () => {};
  try {
    await assert.rejects(
      () => poster({ channel, report: { pdf_b64: Buffer.from('x').toString('base64') } }),
      /missing permissions/,
    );
  } finally {
    console.error = originalError;
  }
});

test('a malformed report surfaces too', async () => {
  // Same reasoning: no PDF reaches the channel, so /record stop must not report
  // success.
  const poster = makeAttachmentPoster();
  const channel = fakeChannel();
  const originalError = console.error;
  console.error = () => {};
  try {
    await assert.rejects(() => poster({ channel, report: {} }));
    assert.equal(channel.calls.length, 0);
  } finally {
    console.error = originalError;
  }
});

test('the SDK never repeats an ambiguous PDF upload or turns it into a permission failure', async () => {
  for (const failure of ['reset', 'server']) {
    const visible = [];
    const makeRequest = async (_url, request) => {
      const pdf = request.body.get('files[0]');
      assert.ok(pdf);
      visible.push(await pdf.text());
      // Permissions may change before a second attempt reaches Discord.
      if (visible.length > 1) return Response.json({ code: 50013 }, { status: 403 });
      if (failure === 'server') return new Response(null, { status: 503 });
      throw Object.assign(new Error('connection reset'), { code: 'ECONNRESET' });
    };
    const client = new Client({
      intents: [],
      rest: { makeRequest: meetingRequestTransport(makeRequest) },
    });
    client.rest.setToken('offline-test');
    try {
      const channel = new TextChannel(null, { id: '100', type: 0 }, client);
      const result = await makeAttachmentPoster()({
        channel,
        report: { pdf_b64: Buffer.from('pdf').toString('base64') },
      });
      assert.deepEqual(result, { status: 'uncertain' });
      assert.deepEqual(visible, ['pdf']);
    } finally {
      await client.destroy();
    }
  }
});

test('a message receipt confirms the PDF only when it includes the uploaded attachment', async () => {
  const pdf = Buffer.from('fixture PDF');
  for (const size of [null, 0, pdf.length]) {
    let writes = 0;
    const result = await makeAttachmentPoster()({
      channel: {
        send: async () => {
          writes++;
          const attachments = new Map();
          if (size !== null) attachments.set('99', { size });
          return { id: '101', attachments };
        },
      },
      report: { pdf_b64: pdf.toString('base64') },
    });
    assert.equal(result.status, size === pdf.length ? 'posted' : 'uncertain');
    assert.equal(writes, 1);
  }
});

test('an ambiguous Discord consent notice does not repeat the announcement', async () => {
  const visible = [];
  const client = new Client({
    intents: [],
    rest: {
      makeRequest: async (_url, request) => {
        visible.push(JSON.parse(request.body).content);
        return new Response(null, { status: 503 });
      },
      retries: 1,
    },
  });
  client.rest.options.makeRequest = meetingRequestTransport(client.rest.options.makeRequest);
  client.rest.setToken('offline-test');
  try {
    const channel = new TextChannel(null, { id: '100', type: 0 }, client);
    await assert.rejects(makeChannelNotifier()({ channel, content: 'Recording is starting' }));
    assert.deepEqual(visible, ['Recording is starting']);
  } finally {
    await client.destroy();
  }
});

test('a rejected PDF does not repeat its fallback notice when that response is lost', async () => {
  let fallback = 0;
  const makeRequest = async (_url, request) => {
    if (typeof request.body !== 'string') return Response.json({ code: 50013 }, { status: 403 });
    fallback++;
    return new Response(null, { status: 503 });
  };
  const client = new Client({
    intents: [],
    rest: { makeRequest: meetingRequestTransport(makeRequest), retries: 1 },
  });
  client.rest.setToken('offline-test');
  try {
    const channel = new TextChannel(null, { id: '100', type: 0 }, client);
    await assert.rejects(makeAttachmentPoster()({ channel, report: { pdf_b64: 'cGRm' } }));
    assert.equal(fallback, 1);
  } finally {
    await client.destroy();
  }
});
