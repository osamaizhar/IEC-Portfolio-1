/**
 * The conversation: each question becomes a turn that fills in as stream events arrive.
 * Starting a new question, pressing Stop or leaving the page aborts the open stream,
 * which closes the connection and stops the model on the server.
 */
import { useCallback, useEffect, useRef, useState } from "react";

import { ApiError, streamAnswer } from "../api/client";
import type {
  Citation,
  DoneEvent,
  RefusalEvent,
  SourceChunk,
  StreamErrorEvent,
} from "../api/types";

export type TurnStatus = "retrieving" | "streaming" | "done" | "refused" | "error" | "stopped";

export interface Turn {
  id: string;
  question: string;
  documentIds: string[] | null;
  status: TurnStatus;
  text: string;
  chunks: SourceChunk[];
  citations: Citation[] | null;
  refusal: RefusalEvent | null;
  error: StreamErrorEvent | null;
  done: DoneEvent | null;
}

export function isActive(turn: Turn): boolean {
  return turn.status === "retrieving" || turn.status === "streaming";
}

// The conversation is kept in sessionStorage so a page refresh (or a dev-server reload)
// does not wipe it. Same trade-off as the token: it lives only in this browser tab and
// is removed on sign-out. Only the last 20 finished turns are kept: each turn carries
// up to 15 source chunks (~30 KB), and sessionStorage allows about 5 MB.
const CHAT_KEY_PREFIX = "sourcedesk.chat.";
const MAX_STORED_TURNS = 20;

function loadTurns(key: string): Turn[] {
  try {
    const raw = sessionStorage.getItem(key);
    const turns = raw ? (JSON.parse(raw) as Turn[]) : [];
    // A stream cannot survive a reload: show it as stopped, not as still loading.
    return turns.map((t) => (isActive(t) ? { ...t, status: "stopped" as const } : t));
  } catch {
    return [];
  }
}

/** Remove every stored conversation (called on sign-out). */
export function clearStoredChats(): void {
  try {
    for (const key of Object.keys(sessionStorage)) {
      if (key.startsWith(CHAT_KEY_PREFIX)) sessionStorage.removeItem(key);
    }
  } catch {
    // Storage blocked: nothing was stored.
  }
}

export function useAsk(userId: string) {
  const storageKey = CHAT_KEY_PREFIX + userId;
  const [turns, setTurns] = useState<Turn[]>(() => loadTurns(storageKey));
  const controller = useRef<AbortController | null>(null);

  useEffect(() => () => controller.current?.abort(), []);

  // Save once no answer is streaming, not on every token.
  useEffect(() => {
    if (turns.some(isActive)) return;
    try {
      sessionStorage.setItem(storageKey, JSON.stringify(turns.slice(-MAX_STORED_TURNS)));
    } catch {
      // Storage full or blocked: the chat still works, it just won't survive a reload.
    }
  }, [turns, storageKey]);

  const update = (id: string, change: (turn: Turn) => Partial<Turn>) =>
    setTurns((all) => all.map((t) => (t.id === id ? { ...t, ...change(t) } : t)));

  const ask = useCallback((question: string, documentIds: string[] | null) => {
    controller.current?.abort();
    const current = new AbortController();
    controller.current = current;
    const id = crypto.randomUUID();

    setTurns((all) => [
      ...all.map((t) => (isActive(t) ? { ...t, status: "stopped" as const } : t)),
      {
        id,
        question,
        documentIds,
        status: "retrieving",
        text: "",
        chunks: [],
        citations: null,
        refusal: null,
        error: null,
        done: null,
      },
    ]);

    streamAnswer(
      { question, ...(documentIds?.length ? { document_ids: documentIds } : {}) },
      {
        onRetrieved: (data) => update(id, () => ({ chunks: data.chunks })),
        onToken: (data) => update(id, (t) => ({ status: "streaming", text: t.text + data.text })),
        onCitations: (data) => update(id, () => ({ citations: data.citations })),
        onDone: (data) => update(id, () => ({ status: "done", done: data })),
        // A refusal can arrive after text was shown (an uncited answer): it replaces it.
        onRefusal: (data) => update(id, () => ({ status: "refused", refusal: data })),
        onError: (data) => update(id, () => ({ status: "error", error: data })),
      },
      current.signal,
    ).catch((error: unknown) => {
      if (current.signal.aborted) return;
      update(id, () => ({
        status: "error",
        error:
          error instanceof ApiError
            ? { code: error.code, message: error.message, request_id: error.requestId }
            : { code: "network_error", message: "Cannot reach the server.", request_id: null },
      }));
    });
  }, []);

  const stop = useCallback(() => {
    controller.current?.abort();
    setTurns((all) => all.map((t) => (isActive(t) ? { ...t, status: "stopped" as const } : t)));
  }, []);

  const clear = useCallback(() => {
    controller.current?.abort();
    setTurns([]);
  }, []);

  return { turns, ask, stop, clear, busy: turns.some(isActive) };
}
