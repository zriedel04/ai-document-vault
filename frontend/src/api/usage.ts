import type { Api } from "./client";
import { type DocumentsError, ERROR_TEXT, errorFor } from "./documents";
import type { components } from "./schema";
import type { Loaded } from "./useDocuments";

export type UsageSummary = components["schemas"]["UsageSummary"];
export type UsageTotals = components["schemas"]["Totals"];
export type ProviderTaskTotals = components["schemas"]["ProviderTaskTotals"];
export type UsageCall = components["schemas"]["UsageCall"];
export type UsageCalls = components["schemas"]["UsageCalls"];
export type UsageTask = UsageCall["task"];
export type UsageProvider = UsageCall["provider"];
export type UsageErrorKind = NonNullable<UsageCall["error_kind"]>;

/**
 * The months the summary takes (`FIRST_YEAR` and `LAST_YEAR` in `api/usage.py`). A month is a UTC
 * month, as the backend computes it: the server keeps no record of the owner's zone.
 */
export const FIRST_YEAR = 2000;
export const LAST_YEAR = 9999;
export const FIRST_MONTH = "2000-01";
export const LAST_MONTH = "9999-12";

/** Calls on one page of the list; the backend allows 1 to 100 (`MAX_PAGE` in `api/usage.py`). */
export const CALLS_PAGE_SIZE = 50;

// Exactly four digits for the year, so comparing two months as text compares them as dates.
const MONTH = /^(\d{4})-(\d{2})$/;

/** The month as year and month (from 1), or null for anything outside the months offered. */
function monthParts(month: string): [number, number] | null {
  const parts = MONTH.exec(month);
  if (parts === null) return null;
  const [year, number] = [Number(parts[1]), Number(parts[2])];
  if (number < 1 || number > 12 || year < FIRST_YEAR || year > LAST_YEAR) return null;
  return [year, number];
}

function monthText(year: number, number: number): string {
  return `${String(year).padStart(4, "0")}-${String(number).padStart(2, "0")}`;
}

/** The UTC month `now` falls in, `YYYY-MM`, kept within the months the backend takes. */
export function currentMonth(now: Date): string {
  // By the year as a number: as text, "275760-09" sorts before "9999-12".
  const year = now.getUTCFullYear();
  if (year < FIRST_YEAR) return FIRST_MONTH;
  if (year > LAST_YEAR) return LAST_MONTH;
  return monthText(year, now.getUTCMonth() + 1);
}

/** The month `delta` months from `month`, or null when that is outside the months offered. */
export function shiftMonth(month: string, delta: number): string | null {
  const parts = monthParts(month);
  if (parts === null) return null;
  const index = parts[0] * 12 + (parts[1] - 1) + delta;
  const shifted = monthText(Math.floor(index / 12), (index % 12) + 1);
  return monthParts(shifted) === null ? null : shifted;
}

const MONTH_NAMES = [
  "January",
  "February",
  "March",
  "April",
  "May",
  "June",
  "July",
  "August",
  "September",
  "October",
  "November",
  "December",
] as const;

/** "December 2026": fixed English names, so the page reads the same in every browser. */
export function monthLabel(month: string): string {
  const parts = monthParts(month);
  if (parts === null) return month;
  return `${MONTH_NAMES[parts[1] - 1] ?? ""} ${String(parts[0])}`;
}

/** What a figure the page cannot show exactly says instead of a wrong number. */
export const NOT_EXACT = "Too large to show exactly";

/**
 * `value` with thousands separators, or null unless it is a whole number from 0 that a JavaScript
 * number holds exactly. The backend sends exact integers, and JSON is parsed into doubles, so a
 * figure above 2^53 - 1 may already have lost its last digits: it is not shown at all.
 */
function wholeDigits(value: number): string | null {
  if (!Number.isSafeInteger(value) || value < 0) return null;
  return String(value).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

/** A count (calls, tokens) with thousands separators, or `NOT_EXACT`. */
export function formatCount(value: number): string {
  return wholeDigits(value) ?? NOT_EXACT;
}

const NANO_PER_DOLLAR = 1_000_000_000n;

/**
 * An estimated cost in whole nano-dollars (US dollars x 10^9) as dollars, computed in integers so
 * no floating-point rounding can change a digit: `$1,234.50`, `$0.0042`, `$0.000000001`. Every
 * digit the estimate has is shown (at least two after the point), since rounding a sub-cent cost
 * to `$0.00` would read as free. `NOT_EXACT` for a value that is not an exact whole number from 0.
 */
export function formatUsd(nanousd: number): string {
  if (wholeDigits(nanousd) === null) return NOT_EXACT;
  const value = BigInt(nanousd);
  const dollars = wholeDigits(Number(value / NANO_PER_DOLLAR)) ?? NOT_EXACT;
  const fraction = (value % NANO_PER_DOLLAR).toString().padStart(9, "0").replace(/0+$/, "");
  return `$${dollars}.${fraction.padEnd(2, "0")}`;
}

/**
 * The estimated cost of a set of calls. The backend sums only the known estimates, so when some
 * `ok` calls have an unknown cost (their model has no price) the sum is a lower bound and says
 * so; when every `ok` call's cost is unknown and nothing was summed, it is unknown.
 */
export function totalCost(totals: UsageTotals): string {
  if (totals.unknown_cost_calls === 0) return formatUsd(totals.est_cost_nanousd);
  if (totals.unknown_cost_calls >= totals.ok_calls && totals.est_cost_nanousd === 0)
    return "Unknown";
  return `At least ${formatUsd(totals.est_cost_nanousd)}`;
}

/** One call's cost: none for a failed call (the provider reported nothing), unknown without a price. */
export function callCost(call: UsageCall): string {
  if (call.est_cost_nanousd !== null) return formatUsd(call.est_cost_nanousd);
  return call.status === "error" ? "None" : "Unknown";
}

/** A token count, or "None" for a failed call, which has none. */
export function tokenCount(value: number | null): string {
  return value === null ? "None" : formatCount(value);
}

const TIME = /^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})(?:\.\d{1,6})?(?:Z|\+00:00)?$/;

/**
 * A ledger time as `2026-11-02 09:31:00 UTC`. The backend stores UTC and sends it without an
 * offset; anything else is not guessed at.
 */
export function formatTime(createdAt: string): string {
  const parts = TIME.exec(createdAt);
  return parts === null ? "Unknown time" : `${parts[1] ?? ""} ${parts[2] ?? ""} UTC`;
}

/** Every value of each, in the order the page shows them; a test compares them with `openapi.json`. */
export const TASK_LABEL: Record<UsageTask, string> = {
  answer: "Answer",
  answer_deep: "Deep answer",
  classify: "Classify",
  query_rewrite: "Query rewrite",
};
export const PROVIDER_LABEL: Record<UsageProvider, string> = {
  anthropic: "Anthropic",
  openai: "OpenAI",
  fake: "Fake (offline tests)",
};
export const ERROR_KIND_LABEL: Record<UsageErrorKind, string> = {
  authentication: "Key refused",
  rate_limited: "Rate limited",
  unavailable: "Provider unavailable",
  timeout: "Timed out",
  invalid_request: "Request refused",
  bad_response: "Bad response",
};

/** Why the usage gave no answer: a documents error, or a request the backend refused (422). */
export type UsageError = DocumentsError | "refused";

export const USAGE_ERROR_TEXT: Record<UsageError, string> = {
  ...ERROR_TEXT,
  "not-found": "The usage could not be loaded. Check that the backend is up to date.",
  unreachable: "The usage could not be loaded. Check that the backend is running.",
  refused: "The backend refused this request for the usage.",
};

/**
 * Only the status code decides an error; the response body is never read or shown, so nothing a
 * server says reaches the page.
 */
function usageError(status: number): UsageError {
  return status === 422 ? "refused" : errorFor(status);
}

/** One UTC month's totals by provider and task (`GET /api/ai/usage/summary`). */
export async function loadSummary(
  api: Api,
  month: string,
): Promise<Loaded<UsageSummary, UsageError>> {
  const { data, response } = await api.GET("/api/ai/usage/summary", {
    params: { query: { month } },
  });
  // An answer for another month would be shown under this month's name: it is not used.
  if (data)
    return data.month === month
      ? { status: "ok", data }
      : { status: "error", error: "unreachable" };
  return { status: "error", error: usageError(response.status) };
}

/** The latest calls, newest first, below the row id `before` when given (`GET /api/ai/usage`). */
export async function loadCalls(
  api: Api,
  before: number | null,
): Promise<Loaded<UsageCalls, UsageError>> {
  const { data, response } = await api.GET("/api/ai/usage", {
    params: {
      query: { limit: CALLS_PAGE_SIZE, ...(before === null ? {} : { before }) },
    },
  });
  if (data) return { status: "ok", data };
  return { status: "error", error: usageError(response.status) };
}

/**
 * The `before` that gives the next page, or null when there is none or it cannot be sent exactly
 * (a row id above 2^53 - 1 was rounded when the JSON was parsed, and would skip or repeat rows).
 */
export function nextCursor(page: UsageCalls): number | null {
  const next = page.next_before;
  return next !== null && Number.isSafeInteger(next) && next >= 1 ? next : null;
}
