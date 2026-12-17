import type { Api } from "./client";
import { ERROR_TEXT, errorFor } from "./documents";
import type { components } from "./schema";
import { SseFormatError, readEvents } from "./sse";
import { ERROR_KIND_LABEL } from "./usage";

export type AskRequest = components["schemas"]["AskRequest"];
export type AskAnswering = components["schemas"]["AskAnswering"];
export type AskAnswer = components["schemas"]["AskAnswer"];
export type AskSegment = components["schemas"]["AskSegment"];
export type AskCitation = components["schemas"]["AskCitation"];
export type AskSource = components["schemas"]["AskSource"];
export type AskFinding = components["schemas"]["AskFinding"];
export type AskServerError = components["schemas"]["AskError"];
export type AskFailure = AskServerError["failure"];
export type SegmentStatus = components["schemas"]["SegmentStatus"];
export type FindingCode = components["schemas"]["FindingCode"];
export type WithheldReason = components["schemas"]["Withheld"];
export type AskProvider = AskAnswering["provider"];

/** The longest question the service takes (`MAX_QUESTION_CHARS` in `retrieval/answer_ranking.py`). */
export const MAX_QUESTION_CHARS = 2000;

/**
 * Why a question got no answer from the service, other than a failure it reported itself: the
 * request was refused by status code (its body is never read), it never reached the backend, or
 * the stream broke off or broke the protocol before its last event.
 */
export type AskRequestError =
  "needs-token" | "no-vault" | "refused" | "unreachable" | "interrupted" | "malformed";

export const ASK_REQUEST_ERROR_TEXT: Record<AskRequestError, string> = {
  "needs-token": ERROR_TEXT["needs-token"],
  "no-vault": ERROR_TEXT["no-vault"],
  refused: "The backend refused this request. Check that the backend is up to date.",
  unreachable: "The question could not be sent. Check that the backend is running.",
  interrupted:
    "The connection ended before the answer arrived. The question may still have been asked; see Usage.",
  malformed: "The backend's answer could not be read. Check that the backend is up to date.",
};

/** Request errors for which nothing reached the service, so asking again cannot ask twice. */
export const RETRYABLE_REQUEST_ERRORS: ReadonlySet<AskRequestError> = new Set(["unreachable"]);

/**
 * The service's failures (`_FAILURE_TEXT` in `answers/ask.py`, and `INTERNAL_ERROR_TEXT` in
 * `api/ask.py`), as this page words them. The page shows these and never the event's own
 * `message`, so nothing a response says is shown as text; a test ties each one to the backend's.
 */
export const ASK_FAILURE_TEXT: Record<AskFailure, string> = {
  invalid_question: `The question must be text of at most ${MAX_QUESTION_CHARS.toLocaleString("en-US")} characters and 64 terms.`,
  no_route: "No model is configured for this task.",
  invalid_choice: "The provider or model chosen is not a valid choice.",
  provider_unavailable: "This provider is not available in this version of the app.",
  retrieval_failed: "The vault could not be searched for this question.",
  provider_error: "The provider could not answer.",
  cut_off: "The answer was longer than the output limit and was cut off.",
  refused: "The model declined to answer.",
  bad_answer: "The model's answer did not have the cited-answer shape.",
  ledger_failed: "The usage ledger could not be written.",
  internal_error: "The question could not be answered.",
};

/** What the page says for a failure the service reported, with the provider's error kind. */
export function failureText(error: AskServerError): string {
  const text = ASK_FAILURE_TEXT[error.failure];
  return error.kind === null ? text : `${text} ${ERROR_KIND_LABEL[error.kind]}.`;
}

export const PROVIDER_NAME: Record<AskProvider, string> = {
  anthropic: "Anthropic",
  openai: "OpenAI",
  fake: "the offline test provider",
};

export const STATUS_LABEL: Record<SegmentStatus, string> = {
  supported: "Supported",
  unverified: "Unverified",
  unsupported: "Unsupported",
  uncited: "Uncited",
};

/** The citation rules (`MESSAGES` in `answers/citations.py`), as this page words them. */
export const FINDING_TEXT: Record<FindingCode, string> = {
  invented_label: "A segment cited a source label that was not given.",
  repeated_label: "A segment cited the same source label more than once.",
  uncited_segment: "A segment cites no source.",
  missing_quote: "A segment cites sources but gives no quote.",
  quote_not_found: "A quote could not be verified in the cited source.",
  empty_segment: "A segment had no text and was removed.",
  empty_answer: "The answer had no segment and did not say evidence is missing.",
  flag_with_claims: "The answer says evidence is missing but still makes claims.",
  missing_note: "The answer says evidence is missing but not what is missing.",
};

export const WITHHELD_TEXT: Record<WithheldReason, string> = {
  database_error: "the vault could not be checked",
  unknown_chunk: "the passage is no longer in the vault",
  missing_document: "its document is no longer in the vault",
  trashed: "its document is in the trash",
  document_local_only: "its document is marked local only",
  label_local_only: "one of its labels is marked local only",
};

// ---- Reading the events -------------------------------------------------------------------

type Json = Record<string, unknown>;

const FAILURES = new Set<string>(Object.keys(ASK_FAILURE_TEXT));
const KINDS = new Set<string>(Object.keys(ERROR_KIND_LABEL));
const PROVIDERS = new Set<string>(Object.keys(PROVIDER_NAME));
const STATUSES = new Set<string>(Object.keys(STATUS_LABEL));
const FINDINGS = new Set<string>(Object.keys(FINDING_TEXT));
const WITHHELD = new Set<string>(Object.keys(WITHHELD_TEXT));
const OUTCOMES = new Set<string>(["answered", "no_passages", "all_withheld"]);
const TASKS = new Set<string>(["answer", "answer_deep"]);

function isObject(value: unknown): value is Json {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
const isText = (value: unknown): value is string => typeof value === "string";
const isTextOrNull = (value: unknown) => value === null || isText(value);
/** A whole number from `min` that a JavaScript number holds exactly. */
const isCount = (value: unknown, min = 0) =>
  typeof value === "number" && Number.isSafeInteger(value) && value >= min;
const isCountOrNull = (value: unknown) => value === null || isCount(value);
const isPage = (value: unknown) => isCount(value, 1);
const isOneOf = (set: ReadonlySet<string>) => (value: unknown) =>
  typeof value === "string" && set.has(value);
function isListOf(value: unknown, item: (entry: unknown) => boolean): boolean {
  return Array.isArray(value) && value.every(item);
}
function has(value: unknown, fields: Record<string, (field: unknown) => boolean>): value is Json {
  return isObject(value) && Object.entries(fields).every(([key, check]) => check(value[key]));
}

const isCitation = (value: unknown) =>
  has(value, {
    label: isText,
    document_id: isText,
    version_id: isText,
    chunk_id: isCount,
    chunk_ids: (ids) => isListOf(ids, isCount),
    page_start: isPage,
    page_end: isPage,
    verified: (flag) => typeof flag === "boolean",
    quote_start: isCountOrNull,
    quote_end: isCountOrNull,
  });

const isSegment = (value: unknown) =>
  has(value, {
    text: isText,
    quote: isTextOrNull,
    status: isOneOf(STATUSES),
    citations: (citations) => isListOf(citations, isCitation),
  });

const isSource = (value: unknown) =>
  has(value, {
    label: isText,
    document_id: isText,
    version_id: isText,
    title: isText,
    page_start: isPage,
    page_end: isPage,
    section_path: (path) => isListOf(path, isText),
    text: isText,
    parts: Array.isArray,
    cited: (flag) => typeof flag === "boolean",
  });

const isFinding = (value: unknown) =>
  has(value, {
    code: isOneOf(FINDINGS),
    segment: isCountOrNull,
    source: isCountOrNull,
    message: isText,
  });

const isWithheld = (value: unknown) => has(value, { chunk_id: isCount, reason: isOneOf(WITHHELD) });

function isAnswering(value: unknown): value is AskAnswering {
  return has(value, { provider: isOneOf(PROVIDERS), model: isText, sources: isCount });
}

function isAnswer(value: unknown): value is AskAnswer {
  return has(value, {
    outcome: isOneOf(OUTCOMES),
    task: isOneOf(TASKS),
    provider: isOneOf(PROVIDERS),
    model: isText,
    prompt_id: isTextOrNull,
    insufficient_evidence: (flag) => typeof flag === "boolean",
    missing: isTextOrNull,
    segments: (segments) => isListOf(segments, isSegment),
    findings: (findings) => isListOf(findings, isFinding),
    sources: (sources) => isListOf(sources, isSource),
    sources_found: isCount,
    sources_withheld: isCount,
    withheld: (withheld) => isListOf(withheld, isWithheld),
    ledger_id: isCountOrNull,
  });
}

function isServerError(value: unknown): value is AskServerError {
  return has(value, {
    failure: isOneOf(FAILURES),
    kind: (kind) => kind === null || isOneOf(KINDS)(kind),
    message: isText,
    retryable: (flag) => typeof flag === "boolean",
  });
}

/** A step of a question in progress, as the page shows it. */
export type AskStage =
  { stage: "waiting" } | { stage: "retrieving" } | { stage: "answering"; answering: AskAnswering };

/** How a question ended. */
export type AskOutcome =
  | { status: "answered"; answer: AskAnswer }
  | { status: "failed"; error: AskServerError }
  | { status: "error"; error: AskRequestError }
  | { status: "cancelled" };

/** The error a refused request stands for, by its status code alone (its body is not read). */
function requestError(status: number): AskRequestError {
  if (status === 422 || status === 404) return "refused";
  const error = errorFor(status);
  return error === "needs-token" || error === "no-vault" ? error : "unreachable";
}

function parse(data: string): unknown {
  try {
    return JSON.parse(data) as unknown;
  } catch {
    return undefined;
  }
}

/**
 * Ask `request` through `POST /api/ask` and read its events: `onStage` hears `retrieving` and
 * `answering` as they come (each once, in that order), and the promise gives the one `result` or
 * `error`. An event of a name this page does not know is skipped, so a newer backend can add one;
 * a known event whose data does not fit its schema, a progress event out of order and a stream
 * that ends without a last event are errors (`malformed`, `interrupted`), never a partial answer.
 *
 * `signal` aborts the request: the promise then gives `cancelled`. The token goes as the API
 * client's `Authorization` header; the question goes in the body, never in the address. Neither
 * the request nor any event is logged.
 */
export async function askQuestion(
  api: Api,
  request: AskRequest,
  signal: AbortSignal,
  onStage: (stage: AskStage) => void,
): Promise<AskOutcome> {
  // Written by the event handler, so kept in an object that the compiler does not narrow.
  const read: {
    outcome: AskOutcome | null;
    bad: boolean;
    responded: boolean;
    step: "waiting" | "retrieving" | "answering";
  } = { outcome: null, bad: false, responded: false, step: "waiting" };
  const refuse = () => {
    read.bad = true;
    return false;
  };
  try {
    const { data, response } = await api.POST("/api/ask", {
      body: request,
      parseAs: "stream",
      signal,
    });
    read.responded = true;
    if (!response.ok) {
      return { status: "error", error: requestError(response.status) };
    }
    const type = response.headers.get("content-type") ?? "";
    if (!type.toLowerCase().startsWith("text/event-stream") || !data) {
      await data?.cancel().catch(() => undefined);
      return { status: "error", error: "malformed" };
    }
    await readEvents(data, ({ event, data: text }) => {
      switch (event) {
        case "retrieving":
          if (read.step !== "waiting" || !isObject(parse(text))) return refuse();
          read.step = "retrieving";
          onStage({ stage: "retrieving" });
          return true;
        case "answering": {
          const answering = parse(text);
          if (read.step !== "retrieving" || !isAnswering(answering)) return refuse();
          read.step = "answering";
          onStage({ stage: "answering", answering });
          return true;
        }
        case "result": {
          const answer = parse(text);
          if (!isAnswer(answer)) return refuse();
          read.outcome = { status: "answered", answer };
          return false;
        }
        case "error": {
          const error = parse(text);
          if (!isServerError(error)) return refuse();
          read.outcome = { status: "failed", error };
          return false;
        }
        default:
          return true;
      }
    });
    if (read.bad) return { status: "error", error: "malformed" };
    // A stream that ended, complete or cut, without its last event.
    return read.outcome ?? { status: "error", error: "interrupted" };
  } catch (error) {
    if (signal.aborted) return { status: "cancelled" };
    if (error instanceof SseFormatError) return { status: "error", error: "malformed" };
    // No response: the request did not reach the service. After one, it may have.
    return { status: "error", error: read.responded ? "interrupted" : "unreachable" };
  }
}

/** "page 4" or "pages 4 to 6". */
export function pagesText(start: number, end: number): string {
  return start === end ? `page ${String(start)}` : `pages ${String(start)} to ${String(end)}`;
}
