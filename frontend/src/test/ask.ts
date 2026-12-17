import type { AskAnswer, AskServerError } from "../api/ask";
import { type FetchFn, TEST_TOKEN, healthyBackend, jsonResponse } from "./render";

// Synthetic ids and text only.
export const DOC_A = "01JA0000000000000000000001";
export const DOC_B = "01JA0000000000000000000002";
export const VERSION_A = "01JB0000000000000000000001";
export const VERSION_B = "01JB0000000000000000000002";

/** An answer of two segments: one supported by S1, one whose quote S2 does not hold. */
export function answer(overrides: Partial<AskAnswer> = {}): AskAnswer {
  return {
    outcome: "answered",
    task: "answer",
    provider: "anthropic",
    model: "claude-test-model",
    prompt_id: "answer.v1",
    insufficient_evidence: false,
    missing: null,
    segments: [
      {
        text: "The final exam is on <b>12 May</b>.",
        quote: "Final exam: 12 May",
        status: "supported",
        citations: [
          {
            label: "S1",
            document_id: DOC_A,
            version_id: VERSION_A,
            chunk_id: 11,
            chunk_ids: [11],
            page_start: 3,
            page_end: 3,
            verified: true,
            quote_start: 4,
            quote_end: 22,
          },
        ],
      },
      {
        text: "Late work loses five points.",
        quote: "five points a day",
        status: "unverified",
        citations: [
          {
            label: "S2",
            document_id: DOC_B,
            version_id: VERSION_B,
            chunk_id: 21,
            chunk_ids: [21, 22],
            page_start: 1,
            page_end: 2,
            verified: false,
            quote_start: null,
            quote_end: null,
          },
        ],
      },
    ],
    findings: [{ code: "quote_not_found", segment: 1, source: 0, message: "server text" }],
    sources: [
      {
        label: "S1",
        document_id: DOC_A,
        version_id: VERSION_A,
        title: "Course syllabus <script>",
        page_start: 3,
        page_end: 3,
        section_path: ["Assessment", "Exams"],
        text: "The Final exam: 12 May in Hall B.",
        parts: [],
        cited: true,
      },
      {
        label: "S2",
        document_id: DOC_B,
        version_id: VERSION_B,
        title: "Late work policy",
        page_start: 1,
        page_end: 2,
        section_path: [],
        text: "Late work is accepted for three days.",
        parts: [],
        cited: true,
      },
    ],
    sources_found: 3,
    sources_withheld: 1,
    withheld: [{ chunk_id: 31, reason: "document_local_only" }],
    ledger_id: 7,
    ...overrides,
  };
}

export function serverError(overrides: Partial<AskServerError> = {}): AskServerError {
  return {
    failure: "provider_error",
    kind: "rate_limited",
    message: "the provider could not answer: the provider's rate limit was reached",
    retryable: true,
    ...overrides,
  };
}

/** `value`, failing the test when it is missing. */
export function present<T>(value: T | null | undefined): T {
  if (value === null || value === undefined) throw new Error("expected a value");
  return value;
}

/** `text` as single UTF-16 code units: the smallest chunks a stream can be cut into. */
export function units(text: string): string[] {
  return Array.from({ length: text.length }, (_, index) => text.charAt(index));
}

/** One event as `frame` in `api/ask.py` writes it: ASCII JSON on one `data:` line. */
export function frame(event: string, data: unknown): string {
  const json = JSON.stringify(data).replace(
    /[\u0080-\uffff]/g,
    (char) => `\\u${char.charCodeAt(0).toString(16).padStart(4, "0")}`,
  );
  return `event: ${event}\ndata: ${json}\n\n`;
}

export const ANSWERING = { provider: "anthropic", model: "claude-test-model", sources: 2 };

/** The events of a question that was answered. */
export function answeredEvents(result: AskAnswer = answer()): string[] {
  return [frame("retrieving", {}), frame("answering", ANSWERING), frame("result", result)];
}

/** A response body that sends `chunks` as they are, then ends, or stays open with `open`. */
export function eventStream(
  chunks: readonly string[],
  options: { open?: boolean; signal?: AbortSignal } = {},
): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder();
  return new ReadableStream({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      if (!options.open) controller.close();
      options.signal?.addEventListener("abort", () => {
        controller.error(new DOMException("aborted", "AbortError"));
      });
    },
  });
}

export function eventResponse(body: ReadableStream<Uint8Array>, status = 200): Response {
  return new Response(body, {
    status,
    headers: { "content-type": "text/event-stream; charset=utf-8", "cache-control": "no-store" },
  });
}

export interface AskCall {
  body: unknown;
  authorization: string | null;
  url: string;
  signal: AbortSignal;
}

/**
 * The real backend's open paths and `POST /api/ask`, which needs the token and answers with
 * `respond` (the events of an answered question by default).
 */
export function askBackend(respond?: (call: AskCall) => Response | Promise<Response>) {
  const calls: AskCall[] = [];
  const fetch: FetchFn = async (input) => {
    const request = input as Request;
    const url = new URL(request.url);
    if (url.pathname !== "/api/ask") return healthyBackend(input);
    if (request.headers.get("authorization") !== `Bearer ${TEST_TOKEN}`)
      return jsonResponse({ detail: "request refused" }, 401);
    const call: AskCall = {
      body: JSON.parse(await request.text()) as unknown,
      authorization: request.headers.get("authorization"),
      url: request.url,
      signal: request.signal,
    };
    calls.push(call);
    return respond
      ? respond(call)
      : eventResponse(eventStream(answeredEvents(), { signal: call.signal }));
  };
  return { fetch, calls };
}
