/**
 * The typed API client: one place that knows the base URL, the auth header and the
 * error shape, so components only call functions and catch `ApiError`.
 */
import { fetchEventSource } from "@microsoft/fetch-event-source";

import type {
  AskRequest,
  AuthResponse,
  CitationsEvent,
  DocumentList,
  DoneEvent,
  ErrorBody,
  Metrics,
  RefusalEvent,
  RetrievedEvent,
  StreamErrorEvent,
  TokenEvent,
  UploadResponse,
  User,
} from "./types";

/**
 * Backend origin. Empty in development: Vite proxies /api to the local FastAPI server.
 * A deployed build sets VITE_API_BASE_URL, because the backend's public URL is only
 * known after it is deployed (and it is baked into the static files at build time).
 */
const API_ORIGIN = (import.meta.env.VITE_API_BASE_URL ?? "").replace(/\/+$/, "");
const API = `${API_ORIGIN}/api/v1`;

/** Full URL for a path the API returns, such as a chunk's `image_url`. */
export function apiUrl(path: string): string {
  return `${API_ORIGIN}${path}`;
}

// ── Token storage ───────────────────────────────────────────────────────────────
// The token lives in memory and in sessionStorage. Trade-off: sessionStorage survives a
// page reload (so a refresh does not log you out) but is cleared when the tab closes
// and is not shared with other tabs, which limits how long a stolen token is useful.
// An httpOnly cookie would hide it from JavaScript entirely, but needs CSRF protection
// and same-site hosting; for a bearer-token API, this is the simpler, common choice.
const TOKEN_KEY = "rag-token";
let token: string | null = readStoredToken();
let unauthorizedHandler: (() => void) | null = null;

function readStoredToken(): string | null {
  try {
    return sessionStorage.getItem(TOKEN_KEY);
  } catch {
    return null; // storage blocked (private mode): stay in memory only
  }
}

export function getToken(): string | null {
  return token;
}

export function setToken(value: string | null): void {
  token = value;
  try {
    if (value) sessionStorage.setItem(TOKEN_KEY, value);
    else sessionStorage.removeItem(TOKEN_KEY);
  } catch {
    // Memory still holds it; nothing else to do.
  }
}

/** Called whenever the server rejects our token, so the app can show the login screen. */
export function onUnauthorized(handler: (() => void) | null): void {
  unauthorizedHandler = handler;
}

function authHeaders(): Record<string, string> {
  return token ? { Authorization: `Bearer ${token}` } : {};
}

// ── Errors ──────────────────────────────────────────────────────────────────────
export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    readonly requestId: string | null = null,
    readonly details: Record<string, unknown> = {},
  ) {
    super(message);
    this.name = "ApiError";
  }
}

function isErrorBody(value: unknown): value is ErrorBody {
  return (
    typeof value === "object" &&
    value !== null &&
    "error" in value &&
    typeof (value as ErrorBody).error?.message === "string"
  );
}

function handleUnauthorized(status: number, sentToken: boolean): void {
  // A 401 on login itself means a wrong password, not an expired session.
  if (status === 401 && sentToken) {
    setToken(null);
    unauthorizedHandler?.();
  }
}

async function errorFromResponse(response: Response, sentToken: boolean): Promise<ApiError> {
  handleUnauthorized(response.status, sentToken);
  let body: unknown = null;
  try {
    body = await response.json();
  } catch {
    // Not JSON (e.g. a proxy error page): fall through to a generic message.
  }
  if (isErrorBody(body)) {
    const { code, message, request_id, details } = body.error;
    return new ApiError(response.status, code, message, request_id, details);
  }
  return new ApiError(
    response.status,
    "http_error",
    response.status >= 500
      ? "The server is not responding. Check that the API is running and try again."
      : `The request failed with status ${response.status}.`,
  );
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const sentToken = Boolean(token);
  let response: Response;
  try {
    response = await fetch(`${API}${path}`, {
      ...init,
      headers: { ...authHeaders(), ...(init.headers as Record<string, string> | undefined) },
    });
  } catch {
    throw new ApiError(0, "network_error", "Cannot reach the server. Check your connection.");
  }
  if (!response.ok) throw await errorFromResponse(response, sentToken);
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

function jsonBody(body: unknown): RequestInit {
  return {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
}

// ── Auth ────────────────────────────────────────────────────────────────────────
export const signup = (email: string, password: string) =>
  request<AuthResponse>("/auth/signup", jsonBody({ email, password }));

export const login = (email: string, password: string) =>
  request<AuthResponse>("/auth/login", jsonBody({ email, password }));

export const fetchMe = () => request<User>("/auth/me");

// ── Documents ───────────────────────────────────────────────────────────────────
export const listDocuments = () => request<DocumentList>("/documents");

export const deleteDocument = (id: string) =>
  request<void>(`/documents/${encodeURIComponent(id)}`, { method: "DELETE" });

/**
 * Upload with progress. fetch() cannot report upload progress, so this uses
 * XMLHttpRequest. `onProgress` gets 0..1 while bytes are sent; after that the server
 * is reading, chunking and embedding the file, which the UI shows as indeterminate.
 */
export function uploadDocument(
  file: File,
  onProgress: (fraction: number) => void,
): Promise<UploadResponse> {
  const sentToken = Boolean(token);
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `${API}/documents`);
    for (const [name, value] of Object.entries(authHeaders())) xhr.setRequestHeader(name, value);
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable) onProgress(event.loaded / event.total);
    };
    xhr.upload.onload = () => onProgress(1);
    xhr.onerror = () =>
      reject(new ApiError(0, "network_error", "Cannot reach the server. Check your connection."));
    xhr.onload = () => {
      // Re-use the fetch error path by wrapping the XHR result in a Response.
      const response = new Response(xhr.responseText || null, {
        status: xhr.status,
        headers: { "Content-Type": xhr.getResponseHeader("Content-Type") ?? "" },
      });
      if (xhr.status === 201) {
        response.json().then(resolve, reject);
      } else {
        errorFromResponse(response, sentToken).then(reject, reject);
      }
    };
    const form = new FormData();
    form.append("file", file);
    xhr.send(form);
  });
}

/** Image bytes need the bearer header, which <img src> cannot send: fetch, then blob. */
export async function fetchImageBlob(imageUrl: string, signal: AbortSignal): Promise<Blob> {
  const sentToken = Boolean(token);
  const response = await fetch(apiUrl(imageUrl), { headers: authHeaders(), signal });
  if (!response.ok) throw await errorFromResponse(response, sentToken);
  return response.blob();
}

// ── Metrics (Bonus C) ───────────────────────────────────────────────────────────
export const fetchMetrics = (days: number) => request<Metrics>(`/metrics?days=${days}`);

// ── Asking (Server-Sent Events) ─────────────────────────────────────────────────
export interface StreamHandlers {
  onRetrieved: (data: RetrievedEvent) => void;
  onToken: (data: TokenEvent) => void;
  onCitations: (data: CitationsEvent) => void;
  onDone: (data: DoneEvent) => void;
  onRefusal: (data: RefusalEvent) => void;
  onError: (data: StreamErrorEvent) => void;
}

/**
 * Stream an answer. Uses fetch-event-source because the browser's EventSource cannot
 * send a POST body or an Authorization header.
 *
 * Errors before the stream starts (422, 429, 503, 401) are ordinary JSON responses and
 * reject this promise with an ApiError. Errors after it starts arrive as an `error`
 * event. Aborting `signal` closes the connection, which also stops the model upstream.
 */
export async function streamAnswer(
  body: AskRequest,
  handlers: StreamHandlers,
  signal: AbortSignal,
): Promise<void> {
  const sentToken = Boolean(token);
  let finished = false;
  await fetchEventSource(`${API}/ask/stream`, {
    method: "POST",
    headers: {
      ...authHeaders(),
      "Content-Type": "application/json",
      Accept: "text/event-stream",
    },
    body: JSON.stringify(body),
    signal,
    // Keep the stream open when the tab is hidden; reopening would ask (and pay) twice.
    openWhenHidden: true,
    async onopen(response) {
      const type = response.headers.get("content-type") ?? "";
      if (response.ok && type.startsWith("text/event-stream")) return;
      throw await errorFromResponse(response, sentToken);
    },
    onmessage(message) {
      if (!message.event) return; // keep-alive comments carry no event
      const data: unknown = JSON.parse(message.data);
      switch (message.event) {
        case "retrieved":
          handlers.onRetrieved(data as RetrievedEvent);
          break;
        case "token":
          handlers.onToken(data as TokenEvent);
          break;
        case "citations":
          handlers.onCitations(data as CitationsEvent);
          break;
        case "done":
          finished = true;
          handlers.onDone(data as DoneEvent);
          break;
        case "refusal":
          finished = true;
          handlers.onRefusal(data as RefusalEvent);
          break;
        case "error":
          finished = true;
          handlers.onError(data as StreamErrorEvent);
          break;
      }
    },
    onclose() {
      if (!finished && !signal.aborted) {
        finished = true;
        handlers.onError({
          code: "stream_closed",
          message: "The answer stopped before it finished. Try again.",
          request_id: null,
        });
      }
    },
    onerror(error) {
      // Never retry automatically: a retry would ask the question (and pay) again.
      throw error;
    },
  });
}
