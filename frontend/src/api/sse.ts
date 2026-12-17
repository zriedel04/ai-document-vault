/**
 * A Server-Sent Events reader for a `fetch` response body.
 *
 * `EventSource` can only send a GET without headers, and `POST /api/ask` takes its question in a
 * JSON body and the access token as an `Authorization` header, so the stream is read here instead.
 * The rules are the HTML standard's "event stream interpretation": a line ends at CR LF, LF or CR
 * (a CR LF split across two chunks is one line end); a line starting with `:` is a comment; a
 * field's value loses one leading space; `data` lines are joined with LF; a blank line dispatches
 * the event (none when it has no `data`); `id`, `retry` and unknown fields are ignored. An event
 * that the stream ends inside, before its blank line, is not dispatched: `finish` says that it was
 * cut off, so a caller can tell a cut stream from a complete one.
 *
 * Nothing here logs or reports the text it reads: an event's data can hold document text.
 */

export interface SseEvent {
  /** The `event` field, or `message` when the event named none. */
  event: string;
  data: string;
}

/**
 * The most characters one event may take (its lines, field names included), so a stream that
 * never ends a line or an event costs bounded memory. Far above what one answer of
 * `POST /api/ask` holds: at most 100 segments of 4,000 characters (`MAX_SEGMENTS`,
 * `MAX_SEGMENT_CHARS`) and the passages of one context budget, even with every character
 * escaped as six ASCII characters.
 */
export const MAX_EVENT_CHARS = 32 * 1024 * 1024;

/** The stream broke the rules this reader can follow: an event too large, or bytes not UTF-8. */
export class SseFormatError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "SseFormatError";
  }
}

export class SseParser {
  // The text of the line not yet ended.
  private line = "";
  // A CR ended the last line, so an LF at the start of the next chunk belongs to it.
  private afterCr = false;
  private eventType = "";
  private data: string[] = [];
  // Characters taken by the event being read, for MAX_EVENT_CHARS.
  private size = 0;
  // Whether any line of an event not yet dispatched has been read (a field or a comment).
  private started = false;

  /** Read `text`, the next decoded part of the stream, and return the events it completed. */
  feed(text: string): SseEvent[] {
    const events: SseEvent[] = [];
    let start = 0;
    for (let index = 0; index < text.length; index += 1) {
      const char = text.charCodeAt(index);
      if (char === 0x0a && this.afterCr && index === start && this.line === "") {
        // The LF of a CR LF whose CR ended the previous line.
        this.afterCr = false;
        start = index + 1;
        continue;
      }
      this.afterCr = false;
      if (char !== 0x0a && char !== 0x0d) continue;
      this.grow(index - start);
      const line = this.line + text.slice(start, index);
      this.line = "";
      if (char === 0x0d) {
        if (text.charCodeAt(index + 1) === 0x0a) index += 1;
        else this.afterCr = index + 1 === text.length;
      }
      start = index + 1;
      const event = this.take(line);
      if (event !== null) events.push(event);
    }
    this.grow(text.length - start);
    this.line += text.slice(start);
    return events;
  }

  /**
   * The end of the stream. True when it ended inside an event (a line or field was read and no
   * blank line followed): that event is dropped, as the standard says, and the stream was cut.
   */
  finish(): boolean {
    const cut = this.started || this.line !== "";
    this.line = "";
    this.afterCr = false;
    this.reset();
    return cut;
  }

  private grow(count: number): void {
    this.size += count + 1;
    if (this.size > MAX_EVENT_CHARS) throw new SseFormatError("an event is too large");
  }

  private reset(): void {
    this.eventType = "";
    this.data = [];
    this.size = 0;
    this.started = false;
  }

  private take(line: string): SseEvent | null {
    if (line === "") {
      const event =
        this.data.length === 0
          ? null
          : {
              event: this.eventType === "" ? "message" : this.eventType,
              data: this.data.join("\n"),
            };
      this.reset();
      return event;
    }
    this.started = true;
    if (line.startsWith(":")) return null;
    const colon = line.indexOf(":");
    const name = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? "" : line.slice(colon + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (name === "event") this.eventType = value;
    else if (name === "data") this.data.push(value);
    return null;
  }
}

/** How a stream ended: `cut` when it ended inside an event, `stopped` when `onEvent` stopped it. */
export type SseEnd = "complete" | "cut" | "stopped";

/**
 * Read every event of `body`, handing each to `onEvent` as it completes. `onEvent` returns false
 * to stop reading (the rest of the stream is cancelled). Rejects with `SseFormatError` for a
 * stream this reader refuses, and with the reader's own error when the request is aborted or the
 * connection fails.
 */
export async function readEvents(
  body: ReadableStream<Uint8Array>,
  onEvent: (event: SseEvent) => boolean,
): Promise<SseEnd> {
  const reader = body.getReader();
  // fatal: the backend sends ASCII, so bytes that are not UTF-8 are damage, not text to repair.
  const decoder = new TextDecoder("utf-8", { fatal: true });
  const parser = new SseParser();
  const decode = (bytes?: Uint8Array): string => {
    try {
      return bytes === undefined ? decoder.decode() : decoder.decode(bytes, { stream: true });
    } catch {
      throw new SseFormatError("the stream is not UTF-8");
    }
  };
  try {
    for (;;) {
      const { done, value } = await reader.read();
      const events = parser.feed(decode(done ? undefined : value));
      for (const event of events) {
        if (!onEvent(event)) {
          await reader.cancel().catch(() => undefined);
          return "stopped";
        }
      }
      if (done) return parser.finish() ? "cut" : "complete";
    }
  } catch (error) {
    await reader.cancel().catch(() => undefined);
    throw error;
  } finally {
    reader.releaseLock();
  }
}
