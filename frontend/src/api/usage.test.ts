import { readFileSync } from "node:fs";

import { describe, expect, it } from "vitest";

import {
  CALLS_PAGE_SIZE,
  ERROR_KIND_LABEL,
  FIRST_MONTH,
  FIRST_YEAR,
  LAST_MONTH,
  LAST_YEAR,
  NOT_EXACT,
  PROVIDER_LABEL,
  TASK_LABEL,
  type UsageCall,
  type UsageTotals,
  callCost,
  currentMonth,
  formatCount,
  formatTime,
  formatUsd,
  monthLabel,
  nextCursor,
  shiftMonth,
  tokenCount,
  totalCost,
} from "./usage";

function totals(overrides: Partial<UsageTotals> = {}): UsageTotals {
  return {
    calls: 3,
    ok_calls: 3,
    error_calls: 0,
    input_tokens: 100,
    cached_tokens: 0,
    output_tokens: 10,
    est_cost_nanousd: 4_200_000,
    unknown_cost_calls: 0,
    ...overrides,
  };
}

function call(overrides: Partial<UsageCall> = {}): UsageCall {
  return {
    id: 1,
    created_at: "2026-12-02T09:31:00",
    task: "answer",
    provider: "anthropic",
    model: "claude-test",
    status: "ok",
    error_kind: null,
    input_tokens: 100,
    cached_tokens: 0,
    output_tokens: 10,
    est_cost_nanousd: 1_000,
    latency_ms: 900,
    doc_count: 2,
    ...overrides,
  };
}

describe("cost formatting", () => {
  it.each([
    [0, "$0.00"],
    [1, "$0.000000001"],
    [4_200_000, "$0.0042"],
    [9_999_999, "$0.009999999"],
    [10_000_000, "$0.01"],
    // 0.1 + 0.2 in doubles is 0.30000000000000004; integers give the exact sum.
    [100_000_000 + 200_000_000, "$0.30"],
    [1_000_000_000, "$1.00"],
    [1_234_500_000_000, "$1,234.50"],
    [123_456_789_123_456, "$123,456.789123456"],
    [Number.MAX_SAFE_INTEGER, "$9,007,199.254740991"],
  ])("shows %d nano-dollars as %s, every digit and no rounding", (nanousd, text) => {
    expect(formatUsd(nanousd)).toBe(text);
  });

  it.each([2 ** 53, 1e21, -1, 1.5, Number.NaN, Number.POSITIVE_INFINITY])(
    "refuses %d instead of showing a number that may be wrong",
    (nanousd) => {
      expect(formatUsd(nanousd)).toBe(NOT_EXACT);
    },
  );

  it("gives a complete total as it is", () => {
    expect(totalCost(totals())).toBe("$0.0042");
    expect(totalCost(totals({ est_cost_nanousd: 0 }))).toBe("$0.00");
  });

  it("marks a total that leaves unknown costs out as a lower bound", () => {
    expect(totalCost(totals({ unknown_cost_calls: 1 }))).toBe("At least $0.0042");
    // A priced call that cost nothing still makes $0.00 a known part of the sum.
    expect(totalCost(totals({ unknown_cost_calls: 2, est_cost_nanousd: 0 }))).toBe(
      "At least $0.00",
    );
  });

  it("calls a total unknown when no ok call had a price", () => {
    expect(totalCost(totals({ unknown_cost_calls: 3, est_cost_nanousd: 0 }))).toBe("Unknown");
  });

  it("gives one call's cost, none for a failed call and unknown without a price", () => {
    expect(callCost(call())).toBe("$0.000001");
    expect(callCost(call({ est_cost_nanousd: 0 }))).toBe("$0.00");
    expect(callCost(call({ est_cost_nanousd: null }))).toBe("Unknown");
    expect(callCost(call({ status: "error", error_kind: "timeout", est_cost_nanousd: null }))).toBe(
      "None",
    );
  });
});

describe("count formatting", () => {
  it("groups thousands and refuses what a number cannot hold exactly", () => {
    expect(formatCount(0)).toBe("0");
    expect(formatCount(999)).toBe("999");
    expect(formatCount(1000)).toBe("1,000");
    expect(formatCount(12_345_678)).toBe("12,345,678");
    expect(formatCount(2 ** 53)).toBe(NOT_EXACT);
    expect(formatCount(-3)).toBe(NOT_EXACT);
    expect(tokenCount(null)).toBe("None");
    expect(tokenCount(1500)).toBe("1,500");
  });
});

describe("months", () => {
  it("starts at the UTC month, not the browser's", () => {
    expect(currentMonth(new Date("2026-12-31T23:30:00-05:00"))).toBe("2027-01");
    expect(currentMonth(new Date("2027-01-01T00:30:00+01:00"))).toBe("2026-12");
  });

  it("reads the month with the UTC getters only", () => {
    // A browser west of UTC on 31 December evening: its local getters still say December.
    const evening = new Date("2027-01-01T01:00:00Z");
    evening.getFullYear = () => 2026;
    evening.getMonth = () => 11;
    expect(currentMonth(evening)).toBe("2027-01");
  });

  it("keeps the start within the months the backend takes", () => {
    expect(currentMonth(new Date("1999-06-01T00:00:00Z"))).toBe(FIRST_MONTH);
    expect(currentMonth(new Date(8.64e15))).toBe(LAST_MONTH);
  });

  it("moves across a year and stops at either end", () => {
    expect(shiftMonth("2026-12", 1)).toBe("2027-01");
    expect(shiftMonth("2027-01", -1)).toBe("2026-12");
    expect(shiftMonth("2026-06", -1)).toBe("2026-05");
    expect(shiftMonth(FIRST_MONTH, -1)).toBeNull();
    expect(shiftMonth(LAST_MONTH, 1)).toBeNull();
    expect(shiftMonth("2000-02", -1)).toBe(FIRST_MONTH);
  });

  it.each(["2026-13", "2026-00", "1999-12", "2026-1", "2026-01\n", " 2026-01"])(
    "takes no month from %j",
    (month) => {
      expect(shiftMonth(month, 0)).toBeNull();
    },
  );

  it("names a month in fixed English", () => {
    expect(monthLabel("2026-12")).toBe("December 2026");
    expect(monthLabel("2000-01")).toBe("January 2000");
  });

  it("offers exactly the months the backend takes", () => {
    const route = readFileSync("../backend/src/vault/api/usage.py", "utf8");
    expect(route).toContain(`FIRST_YEAR: Final = ${String(FIRST_YEAR)}\n`);
    expect(route).toContain(`LAST_YEAR: Final = ${String(LAST_YEAR)}\n`);
    expect([FIRST_MONTH, LAST_MONTH]).toEqual([
      `${String(FIRST_YEAR)}-01`,
      `${String(LAST_YEAR)}-12`,
    ]);
  });
});

describe("times", () => {
  it.each([
    ["2026-11-02T09:31:00", "2026-11-02 09:31:00 UTC"],
    ["2026-11-02T09:31:00.123456", "2026-11-02 09:31:00 UTC"],
    ["2026-11-02T09:31:00Z", "2026-11-02 09:31:00 UTC"],
  ])("shows %s as %s", (time, text) => {
    expect(formatTime(time)).toBe(text);
  });

  it.each(["2026-11-02T09:31:00+02:00", "2026-11-02T09:31:00\n", "yesterday", ""])(
    "does not guess at %j",
    (time) => {
      expect(formatTime(time)).toBe("Unknown time");
    },
  );
});

describe("paging", () => {
  it("pages only by a row id it can send exactly", () => {
    const page = { items: [], limit: CALLS_PAGE_SIZE };
    expect(nextCursor({ ...page, next_before: 41 })).toBe(41);
    expect(nextCursor({ ...page, next_before: null })).toBeNull();
    expect(nextCursor({ ...page, next_before: 2 ** 53 })).toBeNull();
    expect(nextCursor({ ...page, next_before: 0 })).toBeNull();
  });
});

describe("the values the backend sends", () => {
  const schema = JSON.parse(readFileSync("openapi.json", "utf8")) as {
    components: {
      schemas: {
        UsageCall: {
          properties: {
            task: { enum: string[] };
            provider: { enum: string[] };
            error_kind: { anyOf: [{ enum: string[] }, unknown] };
          };
        };
      };
    };
    paths: {
      "/api/ai/usage": { get: { parameters: { name: string; schema: { maximum: number } }[] } };
    };
  };
  const call = schema.components.schemas.UsageCall.properties;

  it("has a label for every task, provider and error kind, and no other", () => {
    expect(Object.keys(TASK_LABEL).sort()).toEqual([...call.task.enum].sort());
    expect(Object.keys(PROVIDER_LABEL).sort()).toEqual([...call.provider.enum].sort());
    expect(Object.keys(ERROR_KIND_LABEL).sort()).toEqual([...call.error_kind.anyOf[0].enum].sort());
  });

  it("asks for no more calls at once than the backend gives", () => {
    const limit = schema.paths["/api/ai/usage"].get.parameters.find(
      (parameter) => parameter.name === "limit",
    );
    expect(CALLS_PAGE_SIZE).toBeLessThanOrEqual(limit?.schema.maximum ?? 0);
  });
});
