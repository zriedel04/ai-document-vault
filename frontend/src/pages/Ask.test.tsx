import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ASK_REQUEST_ERROR_TEXT } from "../api/ask";
import { ERROR_TEXT } from "../api/documents";
import {
  ANSWERING,
  type AskCall,
  DOC_A,
  DOC_B,
  answer,
  askBackend,
  eventResponse,
  eventStream,
  frame,
  present,
  serverError,
} from "../test/ask";
import { TEST_TOKEN, jsonResponse, renderApp } from "../test/render";

const QUESTION = "When is the final exam?";

/** A response body the test writes to event by event. */
function openStream(call: AskCall) {
  const encoder = new TextEncoder();
  let push: (text: string) => void = () => undefined;
  let end: () => void = () => undefined;
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      push = (text) => {
        controller.enqueue(encoder.encode(text));
      };
      end = () => {
        controller.close();
      };
      call.signal.addEventListener("abort", () => {
        controller.error(new DOMException("aborted", "AbortError"));
      });
    },
  });
  return {
    response: eventResponse(body),
    push: (text: string) => {
      push(text);
    },
    end: () => {
      end();
    },
  };
}

let consoleSpies: { mock: { calls: unknown[][] } }[] = [];

beforeEach(() => {
  consoleSpies = (["log", "info", "warn", "error", "debug"] as const).map((method) =>
    vi.spyOn(console, method),
  );
});

afterEach(() => {
  vi.restoreAllMocks();
});

/** Nothing of the question or the answer reached the console. */
function expectNothingLogged() {
  for (const spy of consoleSpies) {
    const written = JSON.stringify(spy.mock.calls);
    for (const text of [QUESTION, "12 May", "Course syllabus", "Hall B"]) {
      expect(written).not.toContain(text);
    }
  }
}

async function ask(question = QUESTION) {
  await userEvent.type(screen.getByRole("textbox", { name: "Question" }), question);
  await userEvent.click(screen.getByRole("button", { name: "Ask" }));
}

describe("Ask page", () => {
  it("opens from the navigation", async () => {
    await renderApp({ token: TEST_TOKEN, fetch: askBackend().fetch });
    await userEvent.click(screen.getByRole("link", { name: "Ask" }));
    expect(screen.getByRole("heading", { level: 2, name: "Ask" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Ask" })).toHaveAttribute("aria-current", "page");
  });

  it("shows the answer with each citation as the server resolved it", async () => {
    const backend = askBackend();
    const { router } = await renderApp({ route: "/ask", token: TEST_TOKEN, fetch: backend.fetch });
    await ask();

    const list = await screen.findByRole("list", { name: "Answer" });
    expect(backend.calls.map((call) => call.body)).toEqual([{ question: QUESTION, deep: false }]);
    // Markup in the model's text is shown as written, never rendered.
    expect(within(list).getByText("The final exam is on <b>12 May</b>.")).toBeInTheDocument();
    expect(document.querySelector("b")).toBeNull();
    expect(document.querySelector("script")).toBeNull();

    const [first, second] = within(list)
      .getAllByRole("listitem", { name: "" })
      .filter((item) => item.parentElement === list);
    expect(first).toBeDefined();
    expect(second).toBeDefined();
    expect(within(present(first)).getByText("Supported")).toBeInTheDocument();
    expect(within(present(first)).getByText("Final exam: 12 May")).toBeInTheDocument();
    expect(within(present(first)).getByText("S1")).toBeInTheDocument();
    expect(within(present(first)).getByText("page 3")).toBeInTheDocument();
    expect(within(present(first)).getByText("Quote found")).toBeInTheDocument();
    expect(
      within(present(first)).getByRole("link", { name: "Course syllabus <script>" }),
    ).toHaveAttribute("href", `/documents/${DOC_A}?page=3`);
    expect(within(present(second)).getByText("Unverified")).toBeInTheDocument();
    expect(within(present(second)).getByText("pages 1 to 2")).toBeInTheDocument();
    expect(within(present(second)).getByText("Quote not found")).toBeInTheDocument();
    expect(within(present(second)).getByRole("link", { name: "Late work policy" })).toHaveAttribute(
      "href",
      `/documents/${DOC_B}?page=1`,
    );

    // Who answered, the passages sent, the citation checks and what was kept back.
    expect(
      screen.getByText("2 passages from your vault went to Anthropic, model claude-test-model."),
    ).toBeInTheDocument();
    const sources = screen.getByRole("list", { name: "Passages sent (2)" });
    expect(within(sources).getByText("The Final exam: 12 May in Hall B.")).toBeInTheDocument();
    expect(within(sources).getByText("Assessment › Exams")).toBeInTheDocument();
    expect(
      screen.getByText("A quote could not be verified in the cited source."),
    ).toBeInTheDocument();
    expect(screen.queryByText("server text")).toBeNull();
    expect(screen.getByText("1 passage: its document is marked local only")).toBeInTheDocument();

    // The question stays out of the address.
    expect(router.state.location.href).toBe("/ask");
    expectNothingLogged();
  });

  it("shows each step as its event arrives and who the passages went to", async () => {
    // Set by the backend's handler, so kept in an object that the compiler does not narrow.
    const opened: { stream: ReturnType<typeof openStream> | null } = { stream: null };
    const backend = askBackend((call) => {
      opened.stream = openStream(call);
      return opened.stream.response;
    });
    await renderApp({ route: "/ask", token: TEST_TOKEN, fetch: backend.fetch });
    await userEvent.click(screen.getByRole("checkbox", { name: /Deep answer/ }));
    await ask();

    expect(await screen.findByText(/Waiting for the vault/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Ask" })).toBeDisabled();
    expect(backend.calls[0]?.body).toEqual({ question: QUESTION, deep: true });

    present(opened.stream).push(frame("retrieving", {}));
    expect(await screen.findByText("Searching the vault for passages.")).toBeInTheDocument();

    present(opened.stream).push(
      frame("answering", { ...ANSWERING, provider: "openai", model: "gpt-test" }),
    );
    expect(await screen.findByText("Waiting for the answer.")).toBeInTheDocument();
    expect(
      screen.getByText("2 passages from your vault went to OpenAI, model gpt-test."),
    ).toBeInTheDocument();

    present(opened.stream).push(frame("result", answer({ provider: "openai", model: "gpt-test" })));
    present(opened.stream).end();
    expect(await screen.findByRole("list", { name: "Answer" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Ask" })).toBeEnabled();
  });

  it("says when the offline fake answered that nothing left the computer", async () => {
    const backend = askBackend((call) =>
      eventResponse(
        eventStream(
          [
            frame("retrieving", {}),
            frame("answering", { provider: "fake", model: "fake-model", sources: 1 }),
            frame("result", answer({ provider: "fake", model: "fake-model" })),
          ],
          { signal: call.signal },
        ),
      ),
    );
    await renderApp({ route: "/ask", token: TEST_TOKEN, fetch: backend.fetch });
    await ask();
    expect(await screen.findByText(/Nothing left this computer\./)).toBeInTheDocument();
  });

  it("cancels the request", async () => {
    const seen: { signal: AbortSignal | null } = { signal: null };
    const backend = askBackend((call) => {
      seen.signal = call.signal;
      const stream = openStream(call);
      stream.push(frame("retrieving", {}));
      return stream.response;
    });
    await renderApp({ route: "/ask", token: TEST_TOKEN, fetch: backend.fetch });
    await ask();
    expect(await screen.findByText("Searching the vault for passages.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(await screen.findByText(/^Cancelled\./)).toBeInTheDocument();
    expect(present(seen.signal).aborted).toBe(true);
    expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();
    expect(screen.getByRole("button", { name: "Ask" })).toBeEnabled();
  });

  it("aborts the request when the page is left", async () => {
    const seen: { signal: AbortSignal | null } = { signal: null };
    const backend = askBackend((call) => {
      seen.signal = call.signal;
      return openStream(call).response;
    });
    const { router } = await renderApp({ route: "/ask", token: TEST_TOKEN, fetch: backend.fetch });
    await ask();
    await waitFor(() => {
      expect(seen.signal).not.toBeNull();
    });
    await router.navigate({ to: "/usage" });
    await waitFor(() => {
      expect(present(seen.signal).aborted).toBe(true);
    });
  });

  it("shows a retryable failure with its fixed text and asks again", async () => {
    const backend = askBackend(() =>
      eventResponse(
        eventStream([
          frame("retrieving", {}),
          frame("answering", ANSWERING),
          backend.calls.length === 1
            ? frame("error", serverError({ message: "Jane Doe" }))
            : frame("result", answer()),
        ]),
      ),
    );
    await renderApp({ route: "/ask", token: TEST_TOKEN, fetch: backend.fetch });
    await ask();
    const alert = await screen.findByRole("alert");
    expect(
      within(alert).getByText("The provider could not answer. Rate limited."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Jane Doe/)).toBeNull();
    // The passages went out before the failure, and the page still says where.
    expect(
      screen.getByText("2 passages from your vault went to Anthropic, model claude-test-model."),
    ).toBeInTheDocument();
    await userEvent.click(within(alert).getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("list", { name: "Answer" })).toBeInTheDocument();
    expect(backend.calls.map((call) => call.body)).toEqual([
      { question: QUESTION, deep: false },
      { question: QUESTION, deep: false },
    ]);
  });

  it("offers no retry for a failure that would fail again", async () => {
    const backend = askBackend(() =>
      eventResponse(
        eventStream([
          frame("error", serverError({ failure: "no_route", kind: null, retryable: false })),
        ]),
      ),
    );
    await renderApp({ route: "/ask", token: TEST_TOKEN, fetch: backend.fetch });
    await ask();
    const alert = await screen.findByRole("alert");
    expect(within(alert).getByText("No model is configured for this task.")).toBeInTheDocument();
    expect(within(alert).queryByRole("button", { name: "Try again" })).toBeNull();
  });

  it("says when the stream ends before the answer", async () => {
    const backend = askBackend(() => eventResponse(eventStream([frame("retrieving", {})])));
    await renderApp({ route: "/ask", token: TEST_TOKEN, fetch: backend.fetch });
    await ask();
    const alert = await screen.findByRole("alert");
    expect(within(alert).getByText(ASK_REQUEST_ERROR_TEXT.interrupted)).toBeInTheDocument();
    expect(within(alert).queryByRole("button", { name: "Try again" })).toBeNull();
  });

  it("says when no passage matched and no model was asked", async () => {
    const backend = askBackend(() =>
      eventResponse(
        eventStream([
          frame("retrieving", {}),
          frame(
            "result",
            answer({
              outcome: "no_passages",
              insufficient_evidence: true,
              segments: [],
              findings: [],
              sources: [],
              sources_found: 0,
              sources_withheld: 0,
              withheld: [],
              prompt_id: null,
              ledger_id: null,
            }),
          ),
        ]),
      ),
    );
    await renderApp({ route: "/ask", token: TEST_TOKEN, fetch: backend.fetch });
    await ask();
    expect(
      await screen.findByText(
        "No passage in the vault matches this question, so no model was asked.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/went to/)).toBeNull();
  });

  it("shows what the model says is missing", async () => {
    const backend = askBackend(() =>
      eventResponse(
        eventStream([
          frame(
            "result",
            answer({
              insufficient_evidence: true,
              missing: "No exam date <i>is</i> given.",
              segments: [],
            }),
          ),
        ]),
      ),
    );
    await renderApp({ route: "/ask", token: TEST_TOKEN, fetch: backend.fetch });
    await ask();
    expect(await screen.findByText("No exam date <i>is</i> given.")).toBeInTheDocument();
    expect(document.querySelector("i")).toBeNull();
  });

  it("brings the token notice back when the token is refused", async () => {
    let refuse = false;
    const backend = askBackend();
    const fetch: typeof backend.fetch = (input) => {
      const request = input as Request;
      if (refuse && new URL(request.url).pathname.startsWith("/api/"))
        return Promise.resolve(jsonResponse({ detail: "request refused" }, 401));
      return backend.fetch(input);
    };
    await renderApp({ route: "/ask", token: TEST_TOKEN, fetch });
    refuse = true;
    await ask();
    expect(await screen.findByText(ERROR_TEXT["needs-token"])).toBeInTheDocument();
  });

  it("asks nothing without access", async () => {
    const backend = askBackend();
    await renderApp({ route: "/ask", fetch: backend.fetch });
    expect(await screen.findByText(ERROR_TEXT["needs-token"])).toBeInTheDocument();
    await userEvent.type(screen.getByRole("textbox", { name: "Question" }), QUESTION);
    expect(screen.getByRole("button", { name: "Ask" })).toBeDisabled();
    expect(backend.calls).toEqual([]);
  });
});
