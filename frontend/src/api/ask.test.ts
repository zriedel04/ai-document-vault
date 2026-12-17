import { readFileSync } from "node:fs";

import { describe, expect, it } from "vitest";

import {
  ANSWERING,
  answer,
  answeredEvents,
  askBackend,
  eventResponse,
  eventStream,
  frame,
  present,
  serverError,
  units,
} from "../test/ask";
import { TEST_TOKEN, jsonResponse } from "../test/render";
import {
  ASK_FAILURE_TEXT,
  type AskStage,
  FINDING_TEXT,
  MAX_QUESTION_CHARS,
  PROVIDER_NAME,
  STATUS_LABEL,
  WITHHELD_TEXT,
  askQuestion,
  failureText,
  pagesText,
} from "./ask";
import { createApi } from "./client";

async function run(
  respond: Parameters<typeof askBackend>[0],
  options: { token?: string | null; signal?: AbortSignal } = {},
) {
  const backend = askBackend(respond);
  const token = options.token === undefined ? TEST_TOKEN : options.token;
  const api = createApi(backend.fetch, () => token);
  const stages: AskStage[] = [];
  const outcome = await askQuestion(
    api,
    { question: "When is the final exam?", deep: false },
    options.signal ?? new AbortController().signal,
    (stage) => stages.push(stage),
  );
  return { outcome, stages, calls: backend.calls };
}

const events = (chunks: string[]) => () => eventResponse(eventStream(chunks));

describe("askQuestion", () => {
  it("posts the question with the token and reads the progress and the answer", async () => {
    const { outcome, stages, calls } = await run(undefined);
    expect(calls).toHaveLength(1);
    expect(calls[0]?.body).toEqual({ question: "When is the final exam?", deep: false });
    expect(calls[0]?.authorization).toBe(`Bearer ${TEST_TOKEN}`);
    // The question goes in the body, never in the address.
    expect(calls[0]?.url).toBe(`${globalThis.location.origin}/api/ask`);
    expect(stages).toEqual([{ stage: "retrieving" }, { stage: "answering", answering: ANSWERING }]);
    expect(outcome).toEqual({ status: "answered", answer: answer() });
  });

  it("reads the answer from a stream split into single characters, with CR LF", async () => {
    const text = answeredEvents().join("").replaceAll("\n", "\r\n");
    const { outcome } = await run(events(units(text)));
    expect(outcome).toEqual({ status: "answered", answer: answer() });
  });

  it("gives the service's failure", async () => {
    const error = serverError();
    const { outcome, stages } = await run(
      events([frame("retrieving", {}), frame("answering", ANSWERING), frame("error", error)]),
    );
    expect(stages).toHaveLength(2);
    expect(outcome).toEqual({ status: "failed", error });
  });

  it("gives a failure that came before any progress", async () => {
    const error = serverError({ failure: "invalid_question", kind: null, retryable: false });
    const { outcome, stages } = await run(events([frame("error", error)]));
    expect(stages).toEqual([]);
    expect(outcome).toEqual({ status: "failed", error });
  });

  it("skips an event it does not know", async () => {
    const [retrieving = "", answering = "", result = ""] = answeredEvents();
    const { outcome } = await run(
      events([retrieving, frame("later", { x: 1 }), answering, ": comment\n\n", result]),
    );
    expect(outcome).toEqual({ status: "answered", answer: answer() });
  });

  it("stops at the last event", async () => {
    const { outcome } = await run(events([...answeredEvents(), frame("error", serverError())]));
    expect(outcome).toEqual({ status: "answered", answer: answer() });
  });

  it.each([
    ["a stream that ends before the last event", [frame("retrieving", {})]],
    ["a stream cut inside the result", [frame("retrieving", {}), "event: result\ndata: {"]],
    ["an empty stream", []],
  ])("calls %s interrupted", async (_name, chunks) => {
    const { outcome } = await run(events(chunks));
    expect(outcome).toEqual({ status: "error", error: "interrupted" });
  });

  it.each([
    ["a result that is not JSON", [frame("retrieving", {}), "event: result\ndata: {x\n\n"]],
    ["a result missing a field", [frame("result", { ...answer(), segments: undefined })]],
    [
      "a segment of an unknown status",
      [
        frame("result", {
          ...answer(),
          segments: [{ text: "x", quote: null, status: "great", citations: [] }],
        }),
      ],
    ],
    [
      "a citation with page 0",
      [
        frame(
          "result",
          answer({
            segments: [
              {
                ...present(answer().segments[0]),
                citations: [{ ...present(answer().segments[0]?.citations[0]), page_start: 0 }],
              },
            ],
          }),
        ),
      ],
    ],
    ["an unknown failure", [frame("error", { ...serverError(), failure: "other" })]],
    ["a retryable that is text", [frame("error", { ...serverError(), retryable: "true" })]],
    [
      "an unknown provider",
      [frame("retrieving", {}), frame("answering", { ...ANSWERING, provider: "x" })],
    ],
    ["answering before retrieving", [frame("answering", ANSWERING)]],
    ["retrieving twice", [frame("retrieving", {}), frame("retrieving", {})]],
  ])("refuses %s", async (_name, chunks) => {
    const { outcome } = await run(events(chunks));
    expect(outcome).toEqual({ status: "error", error: "malformed" });
  });

  it("refuses an answer that is not an event stream", async () => {
    const { outcome } = await run(() => jsonResponse(answer()));
    expect(outcome).toEqual({ status: "error", error: "malformed" });
  });

  it.each([
    [401, "needs-token"],
    [503, "no-vault"],
    [422, "refused"],
    [404, "refused"],
    [500, "unreachable"],
  ] as const)("reads a %i by its status alone", async (status, error) => {
    const { outcome } = await run(() => jsonResponse({ detail: "Jane Doe diagnosis.pdf" }, status));
    expect(outcome).toEqual({ status: "error", error });
  });

  it("asks without a token and is told it needs one", async () => {
    const { outcome, calls } = await run(undefined, { token: null });
    expect(calls).toEqual([]);
    expect(outcome).toEqual({ status: "error", error: "needs-token" });
  });

  it("calls a request that never reached the backend unreachable", async () => {
    const { outcome } = await run(() => Promise.reject(new TypeError("Failed to fetch")));
    expect(outcome).toEqual({ status: "error", error: "unreachable" });
  });

  it("calls a connection lost mid-stream interrupted", async () => {
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new TextEncoder().encode(frame("retrieving", {})));
        controller.error(new TypeError("network error"));
      },
    });
    const { outcome } = await run(() => eventResponse(body));
    expect(outcome).toEqual({ status: "error", error: "interrupted" });
  });

  it("is cancelled by its signal while the stream is open", async () => {
    const controller = new AbortController();
    const { outcome, stages } = await run(
      (call) => {
        setTimeout(() => {
          controller.abort();
        }, 0);
        return eventResponse(
          eventStream([frame("retrieving", {})], { open: true, signal: call.signal }),
        );
      },
      { signal: controller.signal },
    );
    expect(stages).toEqual([{ stage: "retrieving" }]);
    expect(outcome).toEqual({ status: "cancelled" });
  });
});

describe("what the page says", () => {
  const schema = JSON.parse(readFileSync("openapi.json", "utf8")) as {
    components: {
      schemas: Record<string, { enum?: string[]; properties?: Record<string, unknown> }>;
    };
  };
  const values = (name: string) => [...(schema.components.schemas[name]?.enum ?? [])].sort();

  it("has a text for every value the backend sends, and no other", () => {
    expect(Object.keys(ASK_FAILURE_TEXT).sort()).toEqual(
      [...values("AskFailure"), "internal_error"].sort(),
    );
    expect(Object.keys(FINDING_TEXT).sort()).toEqual(values("FindingCode"));
    expect(Object.keys(WITHHELD_TEXT).sort()).toEqual(values("Withheld"));
    expect(Object.keys(STATUS_LABEL).sort()).toEqual(values("SegmentStatus"));
    const answering = schema.components.schemas.AskAnswering?.properties?.provider as {
      enum: string[];
    };
    expect(Object.keys(PROVIDER_NAME).sort()).toEqual([...answering.enum].sort());
  });

  it("words each failure as the backend does", () => {
    const service = readFileSync("../backend/src/vault/answers/ask.py", "utf8");
    const route = readFileSync("../backend/src/vault/api/ask.py", "utf8");
    const ranking = readFileSync("../backend/src/vault/retrieval/answer_ranking.py", "utf8");
    expect(ranking).toContain(`MAX_QUESTION_CHARS: Final = ${String(MAX_QUESTION_CHARS)}\n`);
    expect(ranking).toContain("MAX_QUESTION_TERMS: Final = 64\n");
    for (const [failure, text] of Object.entries(ASK_FAILURE_TEXT)) {
      if (failure === "invalid_question") continue;
      // "No model is configured for this task." as the backend's "no model is configured ...".
      const backend = `"${text.charAt(0).toLowerCase()}${text.slice(1, -1)}"`;
      expect(failure === "internal_error" ? route : service).toContain(backend);
    }
  });

  it("adds the provider's error kind to a provider failure", () => {
    expect(failureText(serverError())).toBe("The provider could not answer. Rate limited.");
    expect(failureText(serverError({ failure: "cut_off", kind: null }))).toBe(
      "The answer was longer than the output limit and was cut off.",
    );
    // The event's own message is never shown.
    expect(failureText(serverError({ message: "Jane Doe" }))).not.toContain("Jane");
  });

  it("names one page or a range", () => {
    expect(pagesText(4, 4)).toBe("page 4");
    expect(pagesText(4, 6)).toBe("pages 4 to 6");
  });
});
