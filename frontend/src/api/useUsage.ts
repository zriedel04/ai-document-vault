import { useCallback, useEffect, useRef, useState } from "react";

import { useApi } from "./api-context";
import { useSessionState } from "./session-context";
import {
  type UsageCall,
  type UsageError,
  type UsageSummary,
  loadCalls,
  loadSummary,
  nextCursor,
} from "./usage";
import { type Request, useRequest } from "./useDocuments";

/** One UTC month's totals; the month is React state only. */
export function useUsageSummary(month: string): Request<UsageSummary, UsageError> {
  const api = useApi();
  return useRequest(month, () => loadSummary(api, month));
}

/** The calls loaded so far, newest first, and how to load the next page. */
export type CallsState =
  | { status: "loading" }
  | { status: "error"; error: UsageError }
  | {
      status: "ok";
      items: UsageCall[];
      /** The `before` of the next page; null when there is none or it cannot be sent exactly. */
      next: number | null;
      /** The backend has older calls the page cannot ask for exactly (`nextCursor`). */
      stranded: boolean;
      loadingMore: boolean;
      moreError: UsageError | null;
    };

export interface Calls {
  state: CallsState;
  loadMore: () => void;
  reload: () => void;
}

/**
 * The latest calls of the ledger, a page at a time: **Load more** adds the page below the oldest
 * call shown (`next_before`), so calls written meanwhile never shift or repeat a row. Only the
 * answer to the latest request is used; a refused token asks the shared session again, so the
 * token notice comes back.
 */
export function useUsageCalls(): Calls {
  const api = useApi();
  const { recheck } = useSessionState();
  const [state, setState] = useState<CallsState>({ status: "loading" });
  const latest = useRef(0);

  const fetchPage = useCallback(
    (before: number | null) => {
      latest.current += 1;
      const request = latest.current;
      void loadCalls(api, before)
        .catch(() => ({ status: "error" as const, error: "unreachable" as const }))
        .then((result) => {
          if (request !== latest.current || result.status === "loading") return;
          if (result.status === "error") {
            if (result.error === "needs-token") recheck();
            setState((previous) =>
              before !== null && previous.status === "ok"
                ? { ...previous, loadingMore: false, moreError: result.error }
                : { status: "error", error: result.error },
            );
            return;
          }
          const page = result.data;
          setState((previous) => {
            const shown = before !== null && previous.status === "ok" ? previous.items : [];
            // Newest first by id: a page only adds calls older than the oldest one shown.
            const added =
              before === null ? page.items : page.items.filter((call) => call.id < before);
            const next = nextCursor(page);
            return {
              status: "ok",
              items: [...shown, ...added],
              next,
              stranded: page.next_before !== null && next === null,
              loadingMore: false,
              moreError: null,
            };
          });
        });
    },
    [api, recheck],
  );

  useEffect(() => {
    fetchPage(null);
    return () => {
      // An answer that arrives after the page is left, or after a newer request, is dropped.
      latest.current += 1;
    };
  }, [fetchPage]);

  const loadMore = useCallback(() => {
    if (state.status !== "ok" || state.next === null || state.loadingMore) return;
    setState({ ...state, loadingMore: true, moreError: null });
    fetchPage(state.next);
  }, [state, fetchPage]);

  const reload = useCallback(() => {
    setState({ status: "loading" });
    fetchPage(null);
  }, [fetchPage]);

  return { state, loadMore, reload };
}
