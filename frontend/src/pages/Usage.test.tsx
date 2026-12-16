import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ERROR_TEXT } from "../api/documents";
import {
  CALLS_PAGE_SIZE,
  USAGE_ERROR_TEXT,
  type UsageCall,
  type UsageCalls,
  type UsageSummary,
  type UsageTotals,
} from "../api/usage";
import { type FetchFn, TEST_TOKEN, healthyBackend, jsonResponse, renderApp } from "../test/render";

// Every test runs on the same fixed day: 16 December 2026, midday UTC.
const NOW = new Date("2026-12-16T12:00:00Z");
// What an error response could carry; none of it may reach the page.
const LEAK = "Jane Doe diagnosis.pdf";

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
});

afterEach(() => {
  vi.useRealTimers();
});

const ZERO: UsageTotals = {
  calls: 0,
  ok_calls: 0,
  error_calls: 0,
  input_tokens: 0,
  cached_tokens: 0,
  output_tokens: 0,
  est_cost_nanousd: 0,
  unknown_cost_calls: 0,
};

function summary(month: string, overrides: Partial<UsageSummary> = {}): UsageSummary {
  return {
    month,
    starts_at: `${month}-01T00:00:00`,
    ends_at: null,
    groups: [],
    total: ZERO,
    ...overrides,
  };
}

/** A month with an Anthropic answer group, a priced classify group and an unpriced OpenAI call. */
function busyMonth(month: string): UsageSummary {
  return summary(month, {
    groups: [
      {
        provider: "anthropic",
        task: "answer",
        calls: 3,
        ok_calls: 2,
        error_calls: 1,
        input_tokens: 12_000,
        cached_tokens: 2_000,
        output_tokens: 1_200,
        est_cost_nanousd: 23_400_000,
        unknown_cost_calls: 0,
      },
      {
        provider: "anthropic",
        task: "classify",
        calls: 1,
        ok_calls: 1,
        error_calls: 0,
        input_tokens: 500,
        cached_tokens: 0,
        output_tokens: 20,
        est_cost_nanousd: 40,
        unknown_cost_calls: 0,
      },
      {
        provider: "openai",
        task: "answer",
        calls: 1,
        ok_calls: 1,
        error_calls: 0,
        input_tokens: 9,
        cached_tokens: 0,
        output_tokens: 3,
        est_cost_nanousd: 0,
        unknown_cost_calls: 1,
      },
    ],
    total: {
      calls: 5,
      ok_calls: 4,
      error_calls: 1,
      input_tokens: 12_509,
      cached_tokens: 2_000,
      output_tokens: 1_223,
      est_cost_nanousd: 23_400_040,
      unknown_cost_calls: 1,
    },
  });
}

function call(id: number, overrides: Partial<UsageCall> = {}): UsageCall {
  return {
    id,
    created_at: `2026-12-${String(10 + (id % 10)).padStart(2, "0")}T09:31:00.250000`,
    task: "answer",
    provider: "anthropic",
    model: "claude-test-model",
    status: "ok",
    error_kind: null,
    input_tokens: 4_000,
    cached_tokens: 1_000,
    output_tokens: 400,
    est_cost_nanousd: 11_700_000,
    latency_ms: 2_345,
    doc_count: 3,
    ...overrides,
  };
}

function page(items: UsageCall[], nextBefore: number | null): UsageCalls {
  return { items, limit: CALLS_PAGE_SIZE, next_before: nextBefore };
}

type Answer = (params: URLSearchParams) => Response | Promise<Response>;

/** The real backend's open paths, plus the two usage routes (with the token they take). */
function backend(answers: { summary?: Answer; calls?: Answer } = {}) {
  const months: (string | null)[] = [];
  const pages: (string | null)[] = [];
  const queries: string[] = [];
  const spy = vi.fn<FetchFn>((input) => {
    const request = input as Request;
    const url = new URL(request.url);
    if (url.pathname === "/api/ai/usage/summary" || url.pathname === "/api/ai/usage") {
      if (request.headers.get("authorization") !== `Bearer ${TEST_TOKEN}`) {
        return Promise.resolve(jsonResponse({ detail: "request refused" }, 401));
      }
      expect(request.method).toBe("GET");
      queries.push(url.search);
      if (url.pathname === "/api/ai/usage/summary") {
        months.push(url.searchParams.get("month"));
        const answer =
          answers.summary ?? ((params) => jsonResponse(summary(params.get("month") ?? "")));
        return Promise.resolve(answer(url.searchParams));
      }
      expect(url.searchParams.get("limit")).toBe(String(CALLS_PAGE_SIZE));
      pages.push(url.searchParams.get("before"));
      const answer = answers.calls ?? (() => jsonResponse(page([], null)));
      return Promise.resolve(answer(url.searchParams));
    }
    return healthyBackend(input);
  });
  return { spy, months, pages, queries };
}

async function openUsage(spy: FetchFn, token: string | undefined = TEST_TOKEN) {
  const rendered = await renderApp({ route: "/usage", fetch: spy, token });
  await screen.findByRole("heading", { level: 2, name: "Usage" });
  return rendered;
}

function monthTable() {
  return screen.findByRole("table", { name: /\(UTC\)$/ });
}

function callsTable() {
  return screen.findByRole("table", { name: "Recent calls" });
}

/** Each row's cells as text, header row first. */
function cells(table: HTMLElement): string[][] {
  return within(table)
    .getAllByRole("row")
    .map((row) => [...row.querySelectorAll("th, td")].map((cell) => cell.textContent));
}

describe("usage page", () => {
  it("is in the navigation", async () => {
    const { spy } = backend();
    await openUsage(spy);
    expect(screen.getByRole("link", { name: "Usage" })).toHaveAttribute("aria-current", "page");
  });

  it("shows the current UTC month by provider and task, with the total", async () => {
    const { spy, months } = backend({
      summary: (params) => jsonResponse(busyMonth(params.get("month") ?? "")),
    });
    await openUsage(spy);

    const table = await monthTable();
    expect(
      screen.getByRole("heading", { level: 3, name: "December 2026 (UTC)" }),
    ).toBeInTheDocument();
    expect(cells(table)).toEqual([
      [
        "Provider",
        "Task",
        "Calls",
        "Errors",
        "Input tokens",
        "Cached tokens",
        "Output tokens",
        "Estimated cost",
      ],
      ["Anthropic", "Answer", "3", "1", "12,000", "2,000", "1,200", "$0.0234"],
      ["Anthropic", "Classify", "1", "0", "500", "0", "20", "$0.00000004"],
      ["OpenAI", "Answer", "1", "0", "9", "0", "3", "Unknown"],
      ["Total", "", "5", "1", "12,509", "2,000", "1,223", "At least $0.02340004"],
    ]);
    expect(months).toEqual(["2026-12"]);
  });

  it("says when some costs are unknown, so the total is a lower bound", async () => {
    const { spy } = backend({
      summary: (params) => jsonResponse(busyMonth(params.get("month") ?? "")),
    });
    await openUsage(spy);
    await monthTable();
    expect(screen.getByText("Some costs are unknown")).toBeInTheDocument();
    expect(
      screen.getByText(
        "1 call used a model with no price in the config, so its cost is not in the estimate. The cost shown is a lower bound.",
      ),
    ).toBeInTheDocument();
  });

  it("gives no unknown-cost note when every cost is known", async () => {
    const month = busyMonth("2026-12");
    const known = summary("2026-12", {
      groups: month.groups.slice(0, 2),
      total: { ...month.total, calls: 4, unknown_cost_calls: 0, ok_calls: 3 },
    });
    const { spy } = backend({ summary: () => jsonResponse(known) });
    await openUsage(spy);
    const table = await monthTable();
    expect(cells(table).at(-1)).toEqual([
      "Total",
      "",
      "4",
      "1",
      "12,509",
      "2,000",
      "1,223",
      "$0.02340004",
    ]);
    expect(screen.queryByText("Some costs are unknown")).not.toBeInTheDocument();
  });

  it("moves to the previous and next month, across the year, and back to this one", async () => {
    const { spy, months } = backend();
    await openUsage(spy);
    await screen.findByText("No AI calls in this month.");

    await userEvent.click(screen.getByRole("button", { name: "Previous month" }));
    await screen.findByRole("heading", { level: 3, name: "November 2026 (UTC)" });
    await screen.findByText("No AI calls in this month.");
    await userEvent.click(screen.getByRole("button", { name: "Next month" }));
    await userEvent.click(screen.getByRole("button", { name: "Next month" }));
    await screen.findByRole("heading", { level: 3, name: "January 2027 (UTC)" });
    await screen.findByText("No AI calls in this month.");
    await userEvent.click(screen.getByRole("button", { name: "This month" }));
    await screen.findByRole("heading", { level: 3, name: "December 2026 (UTC)" });
    await screen.findByText("No AI calls in this month.");

    expect(months).toEqual(["2026-12", "2026-11", "2026-12", "2027-01", "2026-12"]);
  });

  it("takes the month in UTC, not in the browser's zone", async () => {
    vi.setSystemTime(new Date("2026-12-31T23:30:00-05:00"));
    const { spy, months } = backend();
    await openUsage(spy);
    await screen.findByRole("heading", { level: 3, name: "January 2027 (UTC)" });
    await screen.findByText("No AI calls in this month.");
    expect(months).toEqual(["2027-01"]);
  });

  it("offers no month before the first the backend takes", async () => {
    vi.setSystemTime(new Date("2000-01-15T00:00:00Z"));
    const { spy } = backend();
    await openUsage(spy);
    await screen.findByRole("heading", { level: 3, name: "January 2000 (UTC)" });
    expect(screen.getByRole("button", { name: "Previous month" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Next month" })).toBeEnabled();
  });

  it("says so when the ledger is empty", async () => {
    const { spy, pages } = backend();
    await openUsage(spy);
    expect(await screen.findByText("No AI calls in this month.")).toBeInTheDocument();
    expect(await screen.findByText("No AI calls yet.")).toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
    expect(pages).toEqual([null]);
  });

  it("lists the latest calls newest first and loads more below the oldest one", async () => {
    const first = [
      call(12),
      call(11, {
        status: "error",
        error_kind: "timeout",
        input_tokens: null,
        cached_tokens: null,
        output_tokens: null,
        est_cost_nanousd: null,
        latency_ms: 30_000,
        doc_count: 0,
      }),
    ];
    const second = [
      call(9, { provider: "openai", task: "classify", model: "gpt-test", est_cost_nanousd: null }),
      call(4, { est_cost_nanousd: 0 }),
    ];
    const { spy, pages } = backend({
      calls: (params) =>
        jsonResponse(params.get("before") === null ? page(first, 11) : page(second, null)),
    });
    await openUsage(spy);

    let table = await callsTable();
    expect(cells(table)).toEqual([
      [
        "Time",
        "Provider",
        "Task",
        "Model",
        "Result",
        "Input",
        "Cached",
        "Output",
        "Cost",
        "Time taken",
        "Documents",
      ],
      [
        "2026-12-12 09:31:00 UTC",
        "Anthropic",
        "Answer",
        "claude-test-model",
        "OK",
        "4,000",
        "1,000",
        "400",
        "$0.0117",
        "2,345 ms",
        "3",
      ],
      [
        "2026-12-11 09:31:00 UTC",
        "Anthropic",
        "Answer",
        "claude-test-model",
        "Error: Timed out",
        "None",
        "None",
        "None",
        "None",
        "30,000 ms",
        "0",
      ],
    ]);

    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByText("4 calls in all.");
    table = await callsTable();
    expect(
      cells(table)
        .slice(1)
        .map((row) => [row[1], row[2], row[3], row[8]]),
    ).toEqual([
      ["Anthropic", "Answer", "claude-test-model", "$0.0117"],
      ["Anthropic", "Answer", "claude-test-model", "None"],
      ["OpenAI", "Classify", "gpt-test", "Unknown"],
      ["Anthropic", "Answer", "claude-test-model", "$0.00"],
    ]);
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
    expect(pages).toEqual([null, "11"]);
  });

  it("never shows a row twice when a page repeats one", async () => {
    const { spy } = backend({
      calls: (params) =>
        jsonResponse(
          params.get("before") === null
            ? page([call(8), call(7)], 7)
            : page([call(7), call(6)], null),
        ),
    });
    await openUsage(spy);
    await callsTable();
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByText("3 calls in all.");
  });

  it("keeps the calls shown when loading more fails, and loads them on the next try", async () => {
    let failing = true;
    const { spy, pages } = backend({
      calls: (params) => {
        if (params.get("before") === null) return jsonResponse(page([call(5)], 5));
        if (failing) return jsonResponse({ detail: LEAK }, 500);
        return jsonResponse(page([call(2)], null));
      },
    });
    await openUsage(spy);
    await callsTable();
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText("More calls not loaded")).toBeInTheDocument();
    expect(screen.getByText(USAGE_ERROR_TEXT.unreachable)).toBeInTheDocument();
    expect(cells(await callsTable())).toHaveLength(2);
    expect(document.body).not.toHaveTextContent(LEAK);

    failing = false;
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByText("2 calls in all.");
    expect(screen.queryByText("More calls not loaded")).not.toBeInTheDocument();
    expect(pages).toEqual([null, "5", "5"]);
  });

  it("offers no page it cannot ask for exactly", async () => {
    const { spy } = backend({ calls: () => jsonResponse(page([call(3)], 2 ** 53)) });
    await openUsage(spy);
    await callsTable();
    expect(screen.getByText("Older calls exist but cannot be listed here.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
  });

  it.each([
    [500, "unreachable"],
    [503, "no-vault"],
    [404, "not-found"],
    [422, "refused"],
  ] as const)("shows fixed text for a %d and never the response body", async (status, error) => {
    const { spy } = backend({
      summary: () => jsonResponse({ detail: LEAK }, status),
      calls: () => jsonResponse({ detail: LEAK }, status),
    });
    await openUsage(spy);
    expect(await screen.findByText("Usage not loaded")).toBeInTheDocument();
    expect(await screen.findByText("Calls not loaded")).toBeInTheDocument();
    expect(screen.getAllByText(USAGE_ERROR_TEXT[error])).toHaveLength(2);
    expect(document.body).not.toHaveTextContent(LEAK);
  });

  it("does not show another month's totals under this month's name", async () => {
    const { spy } = backend({ summary: () => jsonResponse(busyMonth("2026-11")) });
    await openUsage(spy);
    expect(await screen.findByText("Usage not loaded")).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: /\(UTC\)$/ })).not.toBeInTheDocument();
  });

  it("shows fixed text when the backend does not answer, and tries again", async () => {
    let down = true;
    const { spy, months } = backend({
      summary: (params) =>
        down
          ? Promise.reject(new TypeError(LEAK))
          : jsonResponse(busyMonth(params.get("month") ?? "")),
    });
    await openUsage(spy);
    expect(await screen.findByText("Usage not loaded")).toBeInTheDocument();
    expect(screen.getByText(USAGE_ERROR_TEXT.unreachable)).toBeInTheDocument();
    expect(document.body).not.toHaveTextContent(LEAK);

    down = false;
    const alert = screen.getByText("Usage not loaded").closest("[role=alert]");
    await userEvent.click(within(alert as HTMLElement).getByRole("button", { name: "Try again" }));
    await monthTable();
    expect(months).toEqual(["2026-12", "2026-12"]);
  });

  it("asks for nothing until the browser has an accepted token", async () => {
    const refusedSession = vi.fn<FetchFn>((input) => {
      const { pathname } = new URL((input as Request).url);
      if (pathname === "/api/session")
        return Promise.resolve(jsonResponse({ detail: "request refused" }, 401));
      return backend().spy(input);
    });
    await openUsage(refusedSession);
    expect(await screen.findAllByText(ERROR_TEXT["needs-token"])).not.toHaveLength(0);
    const asked = refusedSession.mock.calls.filter(([input]) =>
      new URL((input as Request).url).pathname.startsWith("/api/ai/"),
    );
    expect(asked).toEqual([]);
  });

  it("asks for the session again once the token is refused, and shows the notice", async () => {
    let accepted = true;
    const spy = vi.fn<FetchFn>((input) => {
      const { pathname } = new URL((input as Request).url);
      if (pathname.startsWith("/api/ai/usage")) {
        accepted = false;
        return Promise.resolve(jsonResponse({ detail: LEAK }, 401));
      }
      if (pathname === "/api/session" && !accepted) {
        return Promise.resolve(jsonResponse({ detail: "request refused" }, 401));
      }
      return healthyBackend(input);
    });
    await openUsage(spy);
    expect(await screen.findByLabelText("Access token")).toBeInTheDocument();
    expect(document.body).not.toHaveTextContent(LEAK);
  });

  it("puts nothing from the ledger in the address", async () => {
    const { spy } = backend({
      summary: (params) => jsonResponse(busyMonth(params.get("month") ?? "")),
    });
    const { router } = await openUsage(spy);
    await monthTable();
    await userEvent.click(screen.getByRole("button", { name: "Previous month" }));
    expect(router.state.location.href).toBe("/usage");
  });
});
