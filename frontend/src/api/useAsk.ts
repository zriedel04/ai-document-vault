import { useCallback, useEffect, useRef, useState } from "react";

import { useApi } from "./api-context";
import { type AskAnswering, type AskOutcome, type AskRequest, askQuestion } from "./ask";
import { useSessionState } from "./session-context";

/** The page's question: idle, running at a step, or ended. `answering` is kept once heard. */
export type AskState =
  | { status: "idle" }
  | {
      status: "running";
      stage: "waiting" | "retrieving" | "answering";
      answering: AskAnswering | null;
    }
  | (AskOutcome & { answering: AskAnswering | null });

export interface Ask {
  state: AskState;
  /** Ask `request`, cancelling a question still running. */
  ask: (request: AskRequest) => void;
  /** Abort the running question. */
  cancel: () => void;
  /** Ask the last question again. */
  retry: () => void;
}

/**
 * One question at a time, kept in React state only: the question is never put in the address,
 * the history or storage, and is gone when the page is left. Leaving the page or asking again
 * aborts the running request, and only the latest question's events change the state. A refused
 * token asks the shared session again, so the token notice comes back.
 */
export function useAsk(): Ask {
  const api = useApi();
  const { recheck } = useSessionState();
  const [state, setState] = useState<AskState>({ status: "idle" });
  const running = useRef<AbortController | null>(null);
  const last = useRef<AskRequest | null>(null);

  const ask = useCallback(
    (request: AskRequest) => {
      running.current?.abort();
      const controller = new AbortController();
      running.current = controller;
      last.current = request;
      let answering: AskAnswering | null = null;
      const current = () => running.current === controller;
      setState({ status: "running", stage: "waiting", answering: null });
      void askQuestion(api, request, controller.signal, (stage) => {
        if (!current()) return;
        if (stage.stage === "answering") answering = stage.answering;
        setState({ status: "running", stage: stage.stage, answering });
      })
        .catch((): AskOutcome => ({ status: "error", error: "unreachable" }))
        .then((outcome) => {
          if (!current()) return;
          running.current = null;
          setState({ ...outcome, answering });
          if (outcome.status === "error" && outcome.error === "needs-token") recheck();
        });
    },
    [api, recheck],
  );

  const cancel = useCallback(() => {
    // The promise then ends as `cancelled`, which sets the state.
    running.current?.abort();
  }, []);

  const retry = useCallback(() => {
    if (last.current !== null) ask(last.current);
  }, [ask]);

  useEffect(
    () => () => {
      const controller = running.current;
      running.current = null;
      controller?.abort();
    },
    [],
  );

  return { state, ask, cancel, retry };
}
