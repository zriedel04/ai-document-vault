import { describe, expect, it } from "vitest";

import { units } from "../test/ask";
import { MAX_EVENT_CHARS, type SseEvent, SseFormatError, SseParser, readEvents } from "./sse";

/** Feed `chunks` one after another and collect every event, then the end of the stream. */
function parseAll(chunks: readonly string[]): { events: SseEvent[]; cut: boolean } {
  const parser = new SseParser();
  const events = chunks.flatMap((chunk) => parser.feed(chunk));
  return { events, cut: parser.finish() };
}

/** Every way of cutting `text` in two, and in single characters. */
function splits(text: string): string[][] {
  const ways = [[text], units(text)];
  for (let at = 1; at < text.length; at += 1) ways.push([text.slice(0, at), text.slice(at)]);
  return ways;
}

function stream(chunks: readonly (string | Uint8Array)[]): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder();
  return new ReadableStream({
    start(controller) {
      for (const chunk of chunks)
        controller.enqueue(typeof chunk === "string" ? encoder.encode(chunk) : chunk);
      controller.close();
    },
  });
}

const TWO = 'event: retrieving\ndata: {}\n\nevent: answering\ndata: {"sources":2}\n\n';
const TWO_EVENTS: SseEvent[] = [
  { event: "retrieving", data: "{}" },
  { event: "answering", data: '{"sources":2}' },
];

describe("SseParser", () => {
  it("reads the backend's frames however the stream is split", () => {
    for (const chunks of splits(TWO)) {
      expect(parseAll(chunks)).toEqual({ events: TWO_EVENTS, cut: false });
    }
  });

  it("reads several events from one chunk", () => {
    expect(parseAll([TWO + TWO])).toEqual({ events: [...TWO_EVENTS, ...TWO_EVENTS], cut: false });
  });

  it.each([
    ["CR LF", "\r\n"],
    ["CR", "\r"],
    ["LF", "\n"],
  ])("ends lines at %s, even split between chunks", (_name, end) => {
    const text = TWO.replaceAll("\n", end);
    for (const chunks of splits(text)) {
      expect(parseAll(chunks)).toEqual({ events: TWO_EVENTS, cut: false });
    }
  });

  it("does not take a CR and a later LF for one line end", () => {
    // CR, then LF in the next chunk *after* text: two line ends, so the blank line dispatches.
    expect(parseAll(["data: a\r", "\n"]).events).toEqual([]);
    expect(parseAll(["data: a\r", "\n", "\n"]).events).toEqual([{ event: "message", data: "a" }]);
    expect(parseAll(["data: a\r\r"]).events).toEqual([{ event: "message", data: "a" }]);
    expect(parseAll(["data: a\n\r\n"]).events).toEqual([{ event: "message", data: "a" }]);
  });

  it("reports a stream cut inside an event and drops that event", () => {
    expect(parseAll(["event: result\ndata: {}\n"])).toEqual({ events: [], cut: true });
    expect(parseAll(["event: result\ndata: {"])).toEqual({ events: [], cut: true });
    expect(parseAll(["event: res"])).toEqual({ events: [], cut: true });
    expect(parseAll([`${TWO}event: result\ndata: {"a`])).toEqual({ events: TWO_EVENTS, cut: true });
  });

  it("is not cut by an empty stream or blank lines between events", () => {
    expect(parseAll([])).toEqual({ events: [], cut: false });
    expect(parseAll(["\n\n", TWO, "\n"])).toEqual({ events: TWO_EVENTS, cut: false });
  });

  it("passes on unknown event names, skips comments and ignores unknown fields", () => {
    expect(
      parseAll([": keep-alive\n\nevent: later\nid: 7\nretry: 10\nfoo: bar\ndata: x\n\n"]).events,
    ).toEqual([{ event: "later", data: "x" }]);
  });

  it("follows the standard's field rules", () => {
    expect(parseAll(["data:x\ndata\ndata:  y\n\n"]).events).toEqual([
      { event: "message", data: "x\n\n y" },
    ]);
    // An event with no data is not dispatched, and its name does not carry over.
    expect(parseAll(["event: retrieving\n\ndata: z\n\n"]).events).toEqual([
      { event: "message", data: "z" },
    ]);
  });

  it("refuses an event larger than the bound, even one never ended", () => {
    const parser = new SseParser();
    const big = "x".repeat(1024 * 1024);
    expect(() => {
      for (let sent = 0; sent <= MAX_EVENT_CHARS; sent += big.length) parser.feed(big);
    }).toThrow(SseFormatError);
  });
});

describe("readEvents", () => {
  it("decodes characters split between chunks and reports a complete stream", async () => {
    const bytes = new TextEncoder().encode("data: é€\n\n");
    const seen: SseEvent[] = [];
    const end = await readEvents(stream([...bytes].map((byte) => Uint8Array.of(byte))), (event) => {
      seen.push(event);
      return true;
    });
    expect(seen).toEqual([{ event: "message", data: "é€" }]);
    expect(end).toBe("complete");
  });

  it("reports a cut stream", async () => {
    expect(await readEvents(stream([`${TWO}event: result\n`]), () => true)).toBe("cut");
  });

  it("stops when asked and cancels the rest", async () => {
    let cancelled = false;
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new TextEncoder().encode(TWO));
      },
      cancel() {
        cancelled = true;
      },
    });
    const seen: string[] = [];
    const end = await readEvents(body, (event) => {
      seen.push(event.event);
      return false;
    });
    expect(end).toBe("stopped");
    expect(seen).toEqual(["retrieving"]);
    expect(cancelled).toBe(true);
  });

  it("refuses bytes that are not UTF-8", async () => {
    await expect(
      readEvents(stream([Uint8Array.of(0x64, 0x61, 0xff, 0x0a, 0x0a)]), () => true),
    ).rejects.toThrow(SseFormatError);
  });

  it("passes on the error of a failed stream", async () => {
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new TextEncoder().encode("event: retrieving\n"));
        controller.error(new TypeError("network"));
      },
    });
    await expect(readEvents(body, () => true)).rejects.toThrow("network");
  });
});
