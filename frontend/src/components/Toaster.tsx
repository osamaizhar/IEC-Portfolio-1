/**
 * Toast notifications. Errors use the API's own message (it is written for users) and
 * show the request id in small type so a failure can be matched to the server logs.
 */
import { CircleCheck, CircleX, X } from "lucide-react";
import { createContext, useCallback, useContext, useMemo, useState } from "react";
import type { ReactNode } from "react";

import { ApiError } from "../api/client";

interface Toast {
  id: number;
  tone: "success" | "error";
  message: string;
  requestId: string | null;
}

interface ToastApi {
  success: (message: string) => void;
  error: (error: unknown, fallback?: string) => void;
}

const ToastContext = createContext<ToastApi | null>(null);
const DISMISS_MS = 6000;
let nextId = 1;

export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<Toast[]>([]);

  const dismiss = useCallback((id: number) => {
    setToasts((all) => all.filter((t) => t.id !== id));
  }, []);

  const push = useCallback(
    (toast: Omit<Toast, "id">) => {
      const id = nextId++;
      setToasts((all) => [...all.slice(-3), { ...toast, id }]); // keep at most 4
      window.setTimeout(() => dismiss(id), DISMISS_MS);
    },
    [dismiss],
  );

  const api = useMemo<ToastApi>(
    () => ({
      success: (message) => push({ tone: "success", message, requestId: null }),
      error: (error, fallback = "Something went wrong.") =>
        push({
          tone: "error",
          message: error instanceof Error ? error.message : fallback,
          requestId: error instanceof ApiError ? error.requestId : null,
        }),
    }),
    [push],
  );

  return (
    <ToastContext.Provider value={api}>
      {children}
      <div
        aria-live="polite"
        className="pointer-events-none fixed inset-x-0 bottom-4 z-50 flex flex-col items-center gap-2 px-4 sm:items-end sm:pr-6"
      >
        {toasts.map((toast) => (
          <div
            key={toast.id}
            role={toast.tone === "error" ? "alert" : "status"}
            className={`pointer-events-auto flex w-full max-w-sm items-start gap-3 rounded-lg border px-4 py-3 shadow-lg ${
              toast.tone === "error"
                ? "border-danger/40 bg-danger-bg text-ink"
                : "border-rule bg-surface text-ink"
            }`}
          >
            {toast.tone === "error" ? (
              <CircleX aria-hidden className="mt-0.5 size-4 shrink-0 text-danger" />
            ) : (
              <CircleCheck aria-hidden className="mt-0.5 size-4 shrink-0 text-mark-ink" />
            )}
            <div className="min-w-0 flex-1 text-sm">
              <p>{toast.message}</p>
              {toast.requestId && (
                <p className="mt-1 text-xs text-muted">Request id {toast.requestId}</p>
              )}
            </div>
            <button
              type="button"
              onClick={() => dismiss(toast.id)}
              className="rounded p-0.5 text-muted hover:text-ink"
              aria-label="Dismiss notification"
            >
              <X aria-hidden className="size-4" />
            </button>
          </div>
        ))}
      </div>
    </ToastContext.Provider>
  );
}

export function useToast(): ToastApi {
  const value = useContext(ToastContext);
  if (!value) throw new Error("useToast must be used inside ToastProvider");
  return value;
}
