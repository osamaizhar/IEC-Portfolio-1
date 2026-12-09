/**
 * Types mirroring the FastAPI schemas (backend/app/schemas.py) and the stream events
 * (backend/app/ask.py). Hand-written so the frontend needs no code generator; keep them
 * in step with the backend when a schema changes.
 */

export interface User {
  id: string;
  email: string;
  created_at: string;
}

export interface AuthResponse {
  access_token: string;
  token_type: "bearer";
  expires_in: number;
  user: User;
}

/** The one error shape every endpoint uses. */
export interface ErrorBody {
  error: {
    code: string;
    message: string;
    request_id: string | null;
    details: Record<string, unknown>;
  };
}

export type DocumentStatus = "processing" | "ready" | "deleting" | "failed";

export interface DocumentOut {
  id: string;
  file_name: string;
  file_type: string;
  size_bytes: number;
  page_count: number;
  chunk_count: number;
  image_count: number;
  /** Passages that looked like hidden instructions and are never used in answers. */
  flagged_chunk_count?: number;
  status: DocumentStatus;
  created_at: string;
}

export interface DocumentList {
  count: number;
  documents: DocumentOut[];
}

export interface UploadResponse {
  document: DocumentOut;
  skipped_units: string[];
  warnings: string[];
}

export interface AskRequest {
  question: string;
  document_ids?: string[];
}

export interface SourceChunk {
  chunk_id: string;
  document_id: string;
  file_name: string;
  file_type: string;
  location_label: string;
  section: string;
  page_start: number | null;
  page_end: number | null;
  modality: "text" | "image";
  similarity: number;
  text: string;
  image_url: string | null;
  cited: boolean;
}

export interface Citation {
  n: number;
  chunk_id: string;
  document_id: string;
  file_name: string;
  location_label: string;
  section: string;
  page_start: number | null;
  page_end: number | null;
  modality: "text" | "image";
  quote: string;
}

export type RefusalReason =
  | "no_documents"
  | "not_in_documents"
  | "off_topic"
  | "prompt_injection"
  | "output_blocked";

// ── Server-Sent Events from POST /ask/stream ───────────────────────────────────
export interface RetrievedEvent {
  count: number;
  chunks: SourceChunk[];
}
export interface TokenEvent {
  text: string;
}
export interface CitationsEvent {
  citations: Citation[];
  cited_chunk_ids: string[];
}
export interface DoneEvent {
  request_id: string | null;
  latency_ms: number;
  input_tokens?: number;
  output_tokens?: number;
  cost_usd?: number;
}
export interface RefusalEvent {
  reason: RefusalReason;
  message: string;
  request_id: string | null;
  latency_ms: number;
}
export interface StreamErrorEvent {
  code: string;
  message: string;
  request_id: string | null;
}

export interface Metrics {
  days: number;
  questions: number;
  answered: number;
  refused: number;
  errors: number;
  refusal_rate: number;
  refusals_by_reason: Partial<Record<RefusalReason, number>>;
  latency_ms: { p50: number | null; p95: number | null };
  tokens: { input: number; output: number };
  cost_usd: { total: number; per_question: number | null };
}
