const MESSAGE_LIMIT = 2000;
export const DELIVERY_ERROR = 'I couldn’t send the full reply. Please try again shortly.';

function preferredBoundary(text, limit, markers, fence) {
  const sources = [
    ...text.matchAll(/^(?:• \[[^\r\n]*\]\(<https?:\/\/[^\r\n]*>\)|<https?:\/\/[^\r\n]*>)$/gm),
  ];
  function keepSourceWhole(boundary) {
    const source = sources.find(
      (line) => line.index < boundary && boundary < line.index + line[0].length,
    );
    // Oversized lines must still make progress through the normal splitter.
    if (!source || source[0].length > MESSAGE_LIMIT) return boundary;
    const end = source.index + source[0].length;
    const heading = headings.findLast((item) => item.index + item[0].length === source.index);
    if (heading && end - heading.index <= MESSAGE_LIMIT) {
      if (heading.index > 0) return heading.index;
      if (end <= limit) return end;
    }
    if (source.index > 0) return source.index;
    return source[0].length <= limit ? source[0].length : boundary;
  }
  const available = text.slice(0, limit);
  const headings = [...available.matchAll(/^ {0,3}#{1,6}[\t ]+[^\r\n]*(?:\r?\n[\t ]*)*/gm)].filter(
    (heading) => {
      let inCode = Boolean(fence);
      for (const marker of markers) {
        if (marker.index >= heading.index) break;
        inCode = !inCode;
      }
      return !inCode;
    },
  );
  // Start a new message before a Markdown heading, keeping its body with it.
  const section = headings.findLast(
    (heading) => available.slice(0, heading.index).trim().length > 0,
  );
  if (section) return keepSourceWhole(section.index);
  // Keep separators with the preceding text. Prefer complete paragraphs and
  // sentences; within whitespace, prefer a line break over a space or tab.
  for (const pattern of [/\r?\n[\t ]*\r?\n/g, /[.!?]["'”’\])]*\s+/g, /\n/g, /\s+/g]) {
    let boundary = 0;
    for (const match of available.matchAll(pattern)) {
      const candidate = match.index + match[0].length;
      // If this part starts with a heading, do not strand it by cutting within
      // the heading line or the blank lines immediately following it.
      const separatesHeading = headings.some(
        (heading) => candidate > heading.index && candidate <= heading.index + heading[0].length,
      );
      if (match.index > 0 && !separatesHeading) boundary = candidate;
    }
    if (boundary) return keepSourceWhole(boundary);
  }
  return keepSourceWhole(limit);
}

/** Split at prose boundaries, balancing fenced code blocks within each message. */
export function chunkForDiscord(text) {
  const chunks = [];
  let remaining = text ?? '';
  let fence = '';
  while (remaining.length) {
    const prefix = fence ? `${fence}\n` : '';
    // Treat fence markers and their (short) language labels as indivisible.
    const markers = [...remaining.matchAll(/```(?:[^\n`]{0,100}\n)?/g)];
    let cut = Math.min(remaining.length, MESSAGE_LIMIT - prefix.length);
    let nextFence;
    while (true) {
      const crossing = markers.find((m) => m.index < cut && m.index + m[0].length > cut);
      if (crossing) cut = crossing.index;
      if (cut < remaining.length) {
        const boundary = preferredBoundary(remaining, cut, markers, fence);
        const marker = markers.find((m) => m.index < boundary && m.index + m[0].length > boundary);
        // A prose boundary inside an opening language label is not usable.
        cut = marker ? marker.index || cut : boundary;
      }
      // Do not split a UTF-16 surrogate pair (e.g. an emoji).
      if (/[\uD800-\uDBFF]/.test(remaining[cut - 1] ?? '')) cut -= 1;
      nextFence = fence;
      for (const marker of markers) {
        if (marker.index >= cut) break;
        nextFence = nextFence ? '' : marker[0].trimEnd();
      }
      const suffixLength = nextFence ? 4 : 0;
      if (prefix.length + cut + suffixLength <= MESSAGE_LIMIT) break;
      cut -= suffixLength;
    }
    const raw = remaining.slice(0, cut);
    const part = cut < remaining.length || nextFence ? raw.replace(/\n$/, '') : raw;
    chunks.push(prefix + part + (nextFence ? '\n```' : ''));
    remaining = remaining.slice(cut);
    fence = nextFence;
  }
  return chunks;
}

function clip(text, limit) {
  if (text.length <= limit) return text;
  let end = Math.max(0, limit - 1);
  if (/[\uD800-\uDBFF]/.test(text[end - 1] ?? '')) end -= 1;
  return text.slice(0, end) + '…';
}

/** Apply per-property and aggregate embed limits without mutating the renderer. */
export function limitEmbeds(embeds) {
  let budget = 6000;
  let omitted = embeds.length > 10;
  const take = (text, limit) => {
    if (text == null) return undefined;
    if (budget === 0) {
      omitted = true;
      return undefined;
    }
    const value = clip(text, Math.min(limit, budget));
    budget -= value.length;
    return value;
  };
  const limited = embeds
    .slice(0, 10)
    .map((embed) => {
      const source = typeof embed.toJSON === 'function' ? embed.toJSON() : embed;
      const out = { ...source };
      for (const [key, limit] of [
        ['title', 256],
        ['description', 4096],
      ]) {
        const value = take(source[key], limit);
        if (value === undefined) delete out[key];
        else out[key] = value;
      }
      if (source.author) {
        const name = take(source.author.name, 256);
        if (name) out.author = { ...source.author, name };
        else delete out.author;
      }
      if (source.footer) {
        const text = take(source.footer.text, 2048);
        if (text) out.footer = { ...source.footer, text };
        else delete out.footer;
      }
      if (source.fields) {
        out.fields = [];
        for (const field of source.fields.slice(0, 25)) {
          if (budget < 2) break;
          const name = take(field.name, Math.min(256, budget - 1));
          const value = take(field.value, 1024);
          out.fields.push({ ...field, name, value });
        }
        if (out.fields.length < source.fields.length) omitted = true;
      }
      return out;
    })
    .filter(
      (embed) =>
        embed.title ||
        embed.description ||
        embed.author ||
        embed.footer ||
        embed.fields?.length ||
        embed.image ||
        embed.thumbnail,
    );
  if (omitted) {
    // An ellipsis also signals entire properties/fields/embeds that no longer fit.
    const last = limited.at(-1);
    if (last) {
      const target = last.fields?.at(-1) ?? last.footer ?? last.author ?? last;
      const key = target.value
        ? 'value'
        : target.text
          ? 'text'
          : target.name
            ? 'name'
            : target.description
              ? 'description'
              : 'title';
      if (target[key]) target[key] = clip(target[key] + '…', target[key].length);
    }
  }
  return limited;
}

/** Keep embeds/files on the first part and mention controls on every part. */
export function discordMessageParts(payload) {
  if (typeof payload === 'string') return chunkForDiscord(payload);
  const { content, embeds, ...rest } = payload;
  const chunks = chunkForDiscord(content);
  if (!chunks.length) chunks.push(content);
  return chunks.map((chunk, index) => {
    if (index === 0) {
      return {
        ...rest,
        ...(chunk !== undefined && { content: chunk }),
        ...(embeds && { embeds: limitEmbeds(embeds) }),
      };
    }
    return {
      content: chunk,
      ...(rest.allowedMentions && { allowedMentions: rest.allowedMentions }),
    };
  });
}

/** Send channel/DM/reply parts in order; report failure and preserve it for callers. */
export async function sendDiscordMessage(send, payload, allowFallback = () => true) {
  try {
    for (const part of discordMessageParts(payload)) await send(part);
  } catch (error) {
    if (!allowFallback(error)) throw error;
    const fallback =
      typeof payload === 'string'
        ? DELIVERY_ERROR
        : { content: DELIVERY_ERROR, allowedMentions: { parse: [] } };
    try {
      await send(fallback);
    } catch {
      /* Delivery may be unavailable altogether. */
    }
    throw error;
  }
}
